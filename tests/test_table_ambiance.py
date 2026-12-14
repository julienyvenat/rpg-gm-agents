"""Pupitre d'ambiance, lot 2 (PA-1, PA-2) : le MJ IA déclenche l'ambiance de la table par outil MCP.

Partie menée par le MJ IA : `set_music_ambiance` passe par la table (opération stable, verrou du MJ respecté). Devant
un MJ humain (consultation), il ne fait que suggérer : l'outil refuse, la suggestion vient de la consultation « scène »
(test_consult.py) et la table refuse aussi (`human_gm_present`, rpg-table).
"""
import asyncio

import pytest

from rpg_gm_agents.errors import GMError
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext, ToolRegistry
from rpg_gm_agents.table_dice import register_rules_tools
from tests.test_table_mode import TABLE, linked
from tests.test_table_rules import RulesTable, player


class AmbianceTable(RulesTable):
    """Double de la table : `set_music_ambiance` versionné, reçu idempotent, verrou du MJ."""
    locked = False

    async def call(self, tool, arguments, *, token, request_id):
        if tool != 'set_music_ambiance':
            return await super().call(tool, arguments, token=token, request_id=request_id)
        self.calls.append((tool, dict(arguments)))
        assert arguments['session_id'] == TABLE
        if arguments['operation_id'] in self.receipts:
            return ToolResult(True, self.receipts[arguments['operation_id']])
        if self.locked:
            return ToolResult(False, {'error': {'code': 'ambiance_locked'}}, 'ambiance_locked')
        self.version += 1
        receipt = {'operation_id': arguments['operation_id'], 'version': self.version,
                   'ambiance': {'ambiance': arguments['ambiance'], 'locked': False}}
        self.receipts[arguments['operation_id']] = receipt
        return ToolResult(True, receipt)


def setup():
    backend = AmbianceTable()
    table, tokens = linked(backend)
    registry = ToolRegistry({}, tokens)
    register_rules_tools(registry, table)
    return backend, registry


def call(registry, args, ctx=None):
    return asyncio.run(registry.call('narrator', 'set_music_ambiance', args, ctx or player()))


def test_the_ai_gm_sets_the_ambiance_of_the_table_once_and_respects_the_lock():
    backend, registry = setup()
    played = call(registry, {'ambiance': 'tension'})
    assert played.ok and played.data['ambiance']['ambiance'] == 'tension'
    sent = [args for tool, args in backend.calls if tool == 'set_music_ambiance']
    assert {k: sent[0][k] for k in ('ambiance', 'expected_version')} == {'ambiance': 'tension', 'expected_version': 5}
    assert call(registry, {'ambiance': 'tension'}).data == played.data and backend.version == 6  # tour rejoué : une fois
    backend.locked = True
    with pytest.raises(GMError) as locked:  # verrou du MJ (PA-9) : le refus garde son code, rien n'est forcé
        call(registry, {'ambiance': 'combat'})
    assert locked.value.reason == 'ambiance_locked'


def test_the_tool_only_offers_the_vocabulary_of_the_library():
    backend, registry = setup()
    refused = call(registry, {'ambiance': 'dubstep'})
    assert not refused.ok and refused.error_code == 'validation_error' and not backend.calls


def test_in_a_human_gm_consultation_the_ai_gm_only_suggests():
    backend, registry = setup()
    gm = CallContext(view='gm', session_id='gm-session', turn_id='turn-1', lang='fr')
    with pytest.raises(GMError) as refused:
        call(registry, {'ambiance': 'tension'}, gm)
    assert refused.value.reason == 'ambiance_suggestion_only'
    assert not [tool for tool, _ in backend.calls if tool == 'set_music_ambiance']
