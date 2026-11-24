"""The AI GM switches the table's display mode through the table's MCP `set_mode` (lot 1)."""
import asyncio
import uuid

import pytest

from rpg_gm_agents.config import Settings
from rpg_gm_agents.db import GameSession, make_engine
from rpg_gm_agents.errors import GMError, UpstreamUnavailable
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext, ToolRegistry
from rpg_gm_agents.table_dice import TableDice, TableLink, register_mode_tool
from sqlmodel import Session

TABLE = str(uuid.uuid4())


class Tokens:
    def __init__(self):
        self.requests = []

    async def token(self, audience, scopes, *, view='gm'):
        self.requests.append((audience, tuple(scopes), view))
        return 'service-token'


class FakeTable:
    """Authoritative table double: version, idempotent receipts and an optional concurrent bump."""

    def __init__(self, mode='narration', bump=False):
        self.mode, self.version, self.bump = mode, 3, bump
        self.calls, self.receipts = [], {}

    async def call(self, tool, arguments, *, token, request_id):
        self.calls.append((tool, dict(arguments)))
        if tool == 'get_table_state':
            return ToolResult(True, {'session_id': TABLE, 'version': self.version, 'mode': self.mode})
        assert tool == 'set_mode' and arguments['session_id'] == TABLE
        if arguments['operation_id'] in self.receipts:
            return ToolResult(True, self.receipts[arguments['operation_id']])
        if self.bump:  # another GM command landed between the read and the write
            self.bump, self.version = False, self.version + 1
        if arguments['expected_version'] != self.version:
            return ToolResult(False, {'error': {'code': 'conflict'}}, 'conflict')
        self.version += 1
        self.mode = arguments['mode']
        receipt = {'operation_id': arguments['operation_id'], 'version': self.version, 'mode': self.mode, 'event_id': str(uuid.uuid4())}
        self.receipts[arguments['operation_id']] = receipt
        return ToolResult(True, receipt)


def linked(backend, env='dev', provider='scripted'):
    engine = make_engine('sqlite://')
    tokens = Tokens()
    table = TableDice(engine, Settings(env=env, provider=provider), tokens, backend=backend)
    with Session(engine) as db:
        db.add(GameSession(id='gm-session', campaign_ref='campaign/x', universe_ref='codex:universe/x', edition_id='e', owner_sub='user/gm'))
        db.flush()
        db.add(TableLink(session_id='gm-session', table_session_id=TABLE, campaign_ref='campaign/x'))
        db.commit()
    return table, tokens


def test_set_mode_reads_version_writes_as_gm_and_is_idempotent():
    backend = FakeTable()
    table, tokens = linked(backend)
    result = asyncio.run(table.set_mode('gm-session', 'combat', 'turn-1'))
    assert result == {'mode': 'combat', 'applied': True, 'version': 4, 'table_session_id': TABLE}
    tool, args = backend.calls[-1]
    assert tool == 'set_mode' and args['expected_version'] == 3 and args['mode'] == 'combat'
    # Writing needs the GM scope; reading only table:read.
    assert ('rpg-table', ('table:state', 'table:write'), 'gm') in tokens.requests
    assert ('rpg-table', ('table:read',), 'gm') in tokens.requests
    # Same turn, same target: the table already shows it, no second write.
    assert asyncio.run(table.set_mode('gm-session', 'combat', 'turn-1'))['applied'] is False
    assert [c[0] for c in backend.calls].count('set_mode') == 1


def test_set_mode_rereads_once_after_a_concurrent_change():
    backend = FakeTable(bump=True)
    table, _ = linked(backend)
    result = asyncio.run(table.set_mode('gm-session', 'exploration', 'turn-2'))
    assert result['applied'] and backend.mode == 'exploration'
    operations = [args['operation_id'] for tool, args in backend.calls if tool == 'set_mode']
    assert len(set(operations)) == 2  # the retry targets the new version under a new operation


def test_set_mode_refuses_unknown_mode_and_requires_binding_outside_dev():
    table, _ = linked(FakeTable())
    with pytest.raises(GMError):
        asyncio.run(table.set_mode('gm-session', 'shopping', 't'))
    production = TableDice(make_engine('sqlite://'), Settings(env='production'), Tokens())
    with pytest.raises(UpstreamUnavailable):
        asyncio.run(production.set_mode('unlinked', 'combat', 't'))
    offline = TableDice(make_engine('sqlite://'), Settings(env='dev', provider='fake'), Tokens())
    assert asyncio.run(offline.set_mode('unlinked', 'combat', 't')) == {'mode': 'combat', 'applied': False, 'reason': 'no_table_binding'}


def test_narrator_tool_only_in_player_narration():
    backend = FakeTable()
    table, tokens = linked(backend)
    registry = ToolRegistry({}, tokens)
    register_mode_tool(registry, table)
    assert [d.name for d in registry.tools_for('narrator')].count('set_table_mode') == 1
    assert 'set_table_mode' not in [d.name for d in registry.tools_for('arbiter')]
    player = CallContext(view='player', session_id='gm-session', turn_id='turn-9')
    result = asyncio.run(registry.call('narrator', 'set_table_mode', {'mode': 'exploration'}, player))
    assert result.ok and result.data['mode'] == 'exploration' and backend.mode == 'exploration'
    invalid = asyncio.run(registry.call('narrator', 'set_table_mode', {'mode': 'lobby'}, player))
    assert not invalid.ok and invalid.error_code == 'validation_error'
    assert not asyncio.run(registry.call('arbiter', 'set_table_mode', {'mode': 'combat'}, player)).ok
    # A human GM's private consultation never changes the table's mode.
    with pytest.raises(GMError):
        asyncio.run(registry.call('narrator', 'set_table_mode', {'mode': 'combat'}, CallContext(view='gm', session_id='gm-session')))
    assert backend.mode == 'exploration'
