"""The AI GM poses and ends conditions through the table and hears of due durations (CDC États sur les jetons, lot 5)."""
import asyncio
import uuid

import pytest

from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.errors import GMError
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext, ToolRegistry
from rpg_gm_agents.table_combat import scene_facts
from rpg_gm_agents.table_dice import register_rules_tools
from rpg_gm_agents.testing.world import calls
from tests.test_table_mode import TABLE, linked
from tests.test_table_rules import RulesTable, player

GOBLIN, HERO = 'token/' + str(uuid.uuid4()), 'token/' + str(uuid.uuid4())
DUE = [{'creature': GOBLIN, 'condition': 'condition/poisoned', 'instance': 'condition/poisoned@' + HERO, 'expires_at': 3600,
        'due': 3600, 'hidden': True}]


class ConditionTable(RulesTable):
    """Table double for the condition tools: versioned, idempotent receipts as the table's MCP returns them."""

    def __init__(self):
        super().__init__()
        self.conditions = {}

    async def call(self, tool, arguments, *, token, request_id):
        if tool == 'list_due_conditions':
            self.calls.append((tool, dict(arguments)))
            return ToolResult(True, {'items': DUE, 'clock': 3600, 'version': self.version})
        if tool == 'list_conditions':
            self.calls.append((tool, dict(arguments)))
            return ToolResult(True, {'available': True, 'round_seconds': 6, 'abilities': [{'id': 'dex', 'name': 'Dex'}],
                                     'conditions': [{'id': 'condition/poisoned', 'name': 'Empoisonné', 'executable': True,
                                                     'effects': ['Désavantage'], 'end_triggers': []}]})
        if tool not in ('pose_condition', 'remove_condition', 'reveal_condition', 'end_concentration'):
            return await super().call(tool, arguments, token=token, request_id=request_id)
        self.calls.append((tool, dict(arguments)))
        # Like the table: a replayed operation answers with its receipt whatever the version, if the command is the same.
        command = {k: v for k, v in arguments.items() if k != 'expected_version'}
        if arguments['operation_id'] in self.receipts:
            known, receipt = self.receipts[arguments['operation_id']]
            return ToolResult(True, receipt) if known == command else ToolResult(False, {'error': {'code': 'conflict'}}, 'conflict')
        if arguments['expected_version'] != self.version:
            return ToolResult(False, {'error': {'code': 'conflict'}}, 'conflict')
        self.version += 1
        if tool == 'pose_condition':
            self.conditions[arguments['target']] = arguments['condition']
            receipt = {'outcome': 'effects', 'version': self.version, 'resolution_id': 'resolution/2',
                       'rules': {'outcome': 'effects', 'effects': [{'brick': 'outcome.d20_test', 'creature': arguments['target'], 'success': False},
                                                                  {'brick': 'effect.apply_condition', 'creature': arguments['target'],
                                                                   'condition': arguments['condition']}]},
                       'applied': [{'brick': 'conditions', 'creature': arguments['target']}], 'unapplied': [],
                       'server_rolls': [{'id': 'saving_throw:' + arguments['target'], 'dice': [3]}],
                       'notices': [{'roll': 'saving_throw:' + arguments['target'], 'message': 'Échec automatique : Paralysé'}]}
        elif tool == 'reveal_condition':
            receipt = {'outcome': 'effects', 'manual': True, 'change': {'type': 'conditions.revealed'}, 'version': self.version}
        else:
            self.conditions.pop(arguments.get('token_id'), None)
            receipt = {'outcome': 'effects', 'version': self.version, 'rules': {'outcome': 'effects', 'effects': [
                {'brick': 'effect.remove_condition', 'creature': GOBLIN, 'condition': 'condition/restrained'}]},
                'applied': [{'brick': 'conditions', 'creature': GOBLIN}], 'unapplied': [], 'server_rolls': []}
        self.receipts[arguments['operation_id']] = (command, receipt)
        return ToolResult(True, receipt)


def setup():
    backend = ConditionTable()
    table, tokens = linked(backend)
    registry = ToolRegistry({}, tokens)
    register_rules_tools(registry, table)
    return backend, registry, tokens


def test_the_ai_gm_poses_and_removes_a_condition_through_the_table_once_per_turn():
    """Acceptation (ET-15) : le MJ IA pose et retire un état par les mêmes outils que le MJ humain."""
    backend, registry, tokens = setup()
    args = {'target': GOBLIN, 'condition': 'condition/restrained', 'source': HERO, 'save': {'ability': 'dex', 'dc': 13},
            'end_triggers': [{'brick': 'end.concentration', 'creature': 'source'}], 'visibility': 'hidden'}
    posed = asyncio.run(registry.call('arbiter', 'pose_condition', args, player()))
    assert posed.ok and posed.data['outcome'] == 'effects' and posed.data['applied'] == [{'brick': 'conditions', 'creature': GOBLIN}]
    assert posed.data['notices'] == ['Échec automatique : Paralysé']
    [sent] = [a for t, a in backend.calls if t == 'pose_condition']
    assert sent['session_id'] == TABLE and sent['save'] == {'ability': 'dex', 'dc': 13} and sent['visibility'] == 'hidden'
    assert sent['lang'] == 'fr' and sent['end_triggers'] == args['end_triggers'] and sent['expected_version'] == 5
    assert ('rpg-table', ('table:state', 'table:write'), 'gm') in tokens.requests
    backend.version += 1  # someone else changed the table before the turn was retried
    again = asyncio.run(registry.call('arbiter', 'pose_condition', args, player()))
    assert again.data == posed.data and backend.version == 7  # a retried turn never poses twice
    ended = asyncio.run(registry.call('narrator', 'end_concentration', {'token_id': HERO}, player())).data
    assert ended['effects'][0]['brick'] == 'effect.remove_condition'
    removed = asyncio.run(registry.call('narrator', 'remove_condition', {'token_id': GOBLIN, 'instance': 'condition/poisoned@' + HERO},
                                        player())).data
    assert removed['outcome'] == 'effects' and backend.version == 9
    revealed = asyncio.run(registry.call('narrator', 'reveal_condition', {'token_id': GOBLIN, 'instance': 'condition/poisoned@' + HERO},
                                         player())).data
    assert revealed['change'] == {'type': 'conditions.revealed'}
    assert 'lang' not in [a for t, a in backend.calls if t == 'reveal_condition'][0]


def test_a_human_gm_consultation_cannot_change_conditions():
    backend, registry, _ = setup()
    consult = CallContext(view='gm', session_id='gm-session', turn_id='consult-1')
    for role, name, args in (('arbiter', 'pose_condition', {'target': GOBLIN, 'condition': 'condition/prone'}),
                             ('narrator', 'remove_condition', {'token_id': GOBLIN, 'instance': 'x'}),
                             ('narrator', 'reveal_condition', {'token_id': GOBLIN, 'instance': 'x'}),
                             ('narrator', 'end_concentration', {'token_id': HERO})):
        with pytest.raises(GMError):
            asyncio.run(registry.call(role, name, args, consult))
    assert not [t for t, _ in backend.calls if t != 'get_table_state']
    assert 'reveal_condition' not in [d.name for d in registry.tools_for('arbiter')]


def test_due_durations_reach_the_ai_gm_in_its_tools_and_scene_facts():
    """Acceptation (ET-9, ET-15) : la durée en heures écoulée est signalée au MJ IA, qui décide ; un état caché est
    signalé comme tel."""
    backend, registry, tokens = setup()
    due = asyncio.run(registry.call('narrator', 'list_due_conditions', {}, player())).data
    assert due == {'items': [{k: DUE[0][k] for k in ('creature', 'condition', 'instance', 'hidden')}], 'clock': 3600}
    assert ('rpg-table', ('table:read',), 'gm') in tokens.requests
    catalog = asyncio.run(registry.call('arbiter', 'list_conditions', {}, player())).data
    assert catalog['conditions'][0]['id'] == 'condition/poisoned' and catalog['abilities'] == ['dex']
    snapshot = {'version': 9, 'combat': None, 'tokens': [
        {'id': GOBLIN, 'name': {'en': 'Goblin'}, 'source_ref': 'codex:npc/goblin', 'visibility': 'public',
         'rules': {'conditions': [{'id': 'condition/poisoned', 'instance': 'condition/poisoned@' + HERO},
                                  {'id': 'condition/prone', 'instance': 'condition/prone'}],
                   'condition_meta': {'condition/poisoned@' + HERO: {'visibility': 'hidden', 'due': 3600},
                                      'condition/prone': {'visibility': 'known'}}}},
        {'id': 'token/spy', 'name': {'en': 'Spy'}, 'source_ref': 'codex:npc/spy', 'visibility': 'gm',
         'rules': {'conditions': [{'id': 'condition/invisible', 'instance': 'condition/invisible'}], 'condition_meta': {}}}]}
    facts = scene_facts(snapshot)
    assert 'Conditions on public tokens (players see them when they see the token): Goblin: condition/prone.' in facts
    assert 'invisible' not in facts and 'Spy' not in facts
    # The hidden due condition is counted, never named, for the narrator who speaks to the players.
    assert 'poisoned' not in facts and '1 secret duration(s) have run out: read list_due_conditions' in facts
    snapshot['tokens'][0]['rules']['condition_meta']['condition/poisoned@' + HERO]['visibility'] = 'known'
    facts = scene_facts(snapshot)
    assert f'condition/poisoned on Goblin (token_id {GOBLIN}, instance condition/poisoned@{HERO})' in facts and 'remove_condition' in facts


def test_scripted_ai_gm_poses_then_removes_a_due_condition():
    """A scripted model (fake provider) reads the due list and ends the condition, as the real AI GM would."""
    backend, registry, _ = setup()
    provider = FakeProvider([calls(('list_due_conditions', {})),
                             calls(('remove_condition', {'token_id': GOBLIN, 'instance': 'condition/poisoned@' + HERO})),
                             'Le poison se dissipe.'])
    limits = Limits(max_tokens_per_turn=100_000, max_tokens_per_session=1_000_000)
    llm = LLMClient(provider, Settings(provider='fake', limits=limits))
    budget = SessionBudget(limits).new_turn()

    async def execute(name, args):
        return registry.render_for_llm('narrator', name, await registry.call('narrator', name, args, player()))

    from rpg_gm_agents.llm.types import Message
    final, _ = asyncio.run(llm.run_tools('narrator', [Message('user', 'Une heure passe.')], registry.specs_for('narrator'),
                                         execute, budget, max_rounds=4, max_tokens=500))
    assert final.content == 'Le poison se dissipe.'
    assert {'pose_condition', 'remove_condition', 'list_due_conditions', 'end_concentration'} <= {t.name for t in provider.requests[0].tools}
    assert [t for t, _ in backend.calls if t in ('list_due_conditions', 'remove_condition')] == ['list_due_conditions', 'remove_condition']
