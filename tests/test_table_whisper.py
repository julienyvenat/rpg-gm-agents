"""The AI GM whispers to one player and reads private replies through the table's MCP (lot 5, COM-2/COM-6)."""
import asyncio
import uuid

import pytest

from rpg_gm_agents.config import Settings
from rpg_gm_agents.db import make_engine
from rpg_gm_agents.errors import GMError, UpstreamUnavailable
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext, ToolRegistry
from rpg_gm_agents.table_dice import TableDice, register_private_tools
from tests.test_table_mode import TABLE, Tokens, linked

HERO, OTHER = str(uuid.uuid4()), str(uuid.uuid4())


class WhisperTable:
    """Table double: idempotent private receipts and a GM inbox."""

    def __init__(self):
        self.calls, self.receipts = [], {}
        self.inbox = [
            {'seq': 4, 'payload': {'actor_sub': 'service/gm-agents', 'to': 'user/alice', 'text': 'Tu vois une lueur.'}},
            {'seq': 5, 'payload': {'actor_sub': 'user/alice', 'to': 'gm', 'text': 'Je la suis discrètement.'}},
            # Chat vocal, lot 3 (CV-10) : dit à la voix au MJ IA, retranscrit par la table.
            {'seq': 7, 'payload': {'actor_sub': 'user/alice', 'to': 'gm', 'text': 'Je fouille discrètement la poche du garde.',
                                   'spoken': True}}]

    async def call(self, tool, arguments, *, token, request_id):
        self.calls.append((tool, dict(arguments)))
        assert arguments['session_id'] == TABLE
        if tool == 'list_private_messages':
            return ToolResult(True, {'items': [m for m in self.inbox if m['seq'] > arguments['after_seq']]})
        assert tool == 'send_private_message'
        receipt = self.receipts.setdefault(arguments['operation_id'],
            {'operation_id': arguments['operation_id'], 'event_id': str(uuid.uuid4()), 'seq': 6})
        return ToolResult(True, receipt)


def test_whisper_targets_a_character_once_per_turn_with_gm_scopes():
    backend = WhisperTable()
    table, tokens = linked(backend)
    result = asyncio.run(table.whisper('gm-session', HERO, '  Tu vois une lueur.  ', 'turn-1'))
    assert result['sent'] and result['table_session_id'] == TABLE
    tool, args = backend.calls[-1]
    assert args['to'] == 'characters:character/' + HERO and args['text'] == 'Tu vois une lueur.'
    assert ('rpg-table', ('table:state', 'table:write'), 'gm') in tokens.requests
    # Same turn, same character, same text: same operation, so a retried turn never whispers twice.
    again = asyncio.run(table.whisper('gm-session', HERO, 'Tu vois une lueur.', 'turn-1'))
    assert again['event_id'] == result['event_id']
    assert len({a['operation_id'] for t, a in backend.calls if t == 'send_private_message'}) == 1
    other = asyncio.run(table.whisper('gm-session', OTHER, 'Tu vois une lueur.', 'turn-1'))
    assert other['event_id'] != result['event_id']


def test_whisper_validation_and_binding():
    table, _ = linked(WhisperTable())
    for character, text in (('not-a-uuid', 'x'), (HERO, ' '), (HERO, 'x' * 2001)):
        with pytest.raises(GMError):
            asyncio.run(table.whisper('gm-session', character, text, 't'))
    production = TableDice(make_engine('sqlite://'), Settings(env='production'), Tokens())
    with pytest.raises(UpstreamUnavailable):
        asyncio.run(production.whisper('unlinked', HERO, 'x', 't'))
    offline = TableDice(make_engine('sqlite://'), Settings(env='dev', provider='fake'), Tokens())
    assert asyncio.run(offline.whisper('unlinked', HERO, 'x', 't')) == {'sent': False, 'reason': 'no_table_binding'}


def test_private_replies_are_player_answers_read_with_table_read():
    backend = WhisperTable()
    table, tokens = linked(backend)
    assert asyncio.run(table.private_replies('gm-session')) == {'items': [
        {'seq': 5, 'from': 'user/alice', 'text': 'Je la suis discrètement.'},
        {'seq': 7, 'from': 'user/alice', 'text': 'Je fouille discrètement la poche du garde.', 'spoken': True}]}
    assert ('rpg-table', ('table:read',), 'gm') in tokens.requests
    assert asyncio.run(table.private_replies('gm-session', 7)) == {'items': []}


def test_narrator_tools_only_in_player_narration_and_for_session_characters():
    backend = WhisperTable()
    table, tokens = linked(backend)
    registry = ToolRegistry({}, tokens)
    register_private_tools(registry, table)
    names = [d.name for d in registry.tools_for('narrator')]
    assert 'send_private_message' in names and 'read_private_replies' in names
    assert 'send_private_message' not in [d.name for d in registry.tools_for('arbiter')]
    player = CallContext(view='player', session_id='gm-session', turn_id='turn-3', character_ids=frozenset({HERO}))
    sent = asyncio.run(registry.call('narrator', 'send_private_message', {'character_id': HERO, 'text': 'Psst.'}, player))
    assert sent.ok and sent.data['sent']
    # A character outside the session is refused before any table call.
    calls = len(backend.calls)
    with pytest.raises(GMError):
        asyncio.run(registry.call('narrator', 'send_private_message', {'character_id': OTHER, 'text': 'Psst.'}, player))
    assert len(backend.calls) == calls
    assert not asyncio.run(registry.call('narrator', 'send_private_message', {'text': 'Psst.'}, player)).ok
    replies = asyncio.run(registry.call('narrator', 'read_private_replies', {}, player))
    assert replies.ok and replies.data['items'][0]['text'] == 'Je la suis discrètement.'
    # A human GM's private consultation never whispers on their behalf.
    with pytest.raises(GMError):
        asyncio.run(registry.call('narrator', 'send_private_message', {'character_id': HERO, 'text': 'x'},
                                  CallContext(view='gm', session_id='gm-session')))
