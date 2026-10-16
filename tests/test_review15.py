"""Independent failure-state and retry identity checks for remote dice."""
import asyncio
from uuid import uuid4

import pytest

from rpg_gm_agents.errors import Conflict, UpstreamUnavailable
from rpg_gm_agents.table_dice import RemoteRoller, TableDice
from rpg_gm_agents.config import Settings
from rpg_gm_agents.db import make_engine, GameSession
from sqlmodel import Session
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider


def test_uncertain_remote_roll_blocks_later_local_resolution():
    class FailedTable:
        def __init__(self):
            self.calls = 0
        async def call(self, *args, **kwargs):
            self.calls += 1
            raise UpstreamUnavailable()
    async def run():
        service = FailedTable()
        roller = RemoteRoller(service, str(uuid4()), 'session/gm', 'turn-1', 'public', 'en')
        for reason in ('attack', 'damage'):
            with pytest.raises(UpstreamUnavailable):
                await roller.roll('1d20', reason)
        assert roller.failed and roller.rolls == [] and service.calls == 1
    asyncio.run(run())


def test_retry_identity_and_pending_consult_survive_process_recreation(tmp_path):
    class InterruptedBackend:
        def __init__(self):
            self.arguments = []
        async def call(self, tool, arguments, **kwargs):
            self.arguments.append(dict(arguments))
            if len(self.arguments) == 1:
                raise UpstreamUnavailable()
            return ToolResult(True, {'operation_id': arguments['operation_id']})
    engine = make_engine('sqlite:///' + str(tmp_path / 'gm.sqlite'))
    backend = InterruptedBackend()
    service = TableDice(engine, Settings(), StaticTokenProvider({'rpg-table': 'offline-test-token'}), backend=backend)
    operation = str(uuid4())
    args = {'session_id': str(uuid4()), 'operation_id': operation, 'expression': '1d20'}
    result = asyncio.run(service.call('roll', args, retry=True))
    assert result['operation_id'] == operation and backend.arguments == [args, args]
    session = str(uuid4())
    with Session(engine) as db:
        db.add(GameSession(id=session, campaign_ref='campaign/review', universe_ref='universe/review', edition_id='review', owner_sub='user/review'))
        db.commit()
    assert service.begin_consult(session, operation, ['actor', 'question', 'en']) is None
    engine.dispose()
    restarted_engine = make_engine('sqlite:///' + str(tmp_path / 'gm.sqlite'))
    restarted = TableDice(restarted_engine, Settings(), StaticTokenProvider({'rpg-table': 'offline-test-token'}), backend=backend)
    with pytest.raises(Conflict):
        restarted.begin_consult(session, operation, ['actor', 'question', 'en'])
    assert len(backend.arguments) == 2
    restarted_engine.dispose()
