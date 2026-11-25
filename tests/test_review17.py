"""Independent authorization timing regression for the table bridge."""
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from rpg_gm_agents.auth import Principal
from rpg_gm_agents.errors import Unauthorized
from rpg_gm_agents.table_bridge import TableBridge


def test_machine_expiring_during_remote_authorization_is_rejected(monkeypatch):
    from rpg_gm_agents import table_bridge
    clock = [1000.0]
    monkeypatch.setattr(table_bridge.time, 'time', lambda: clock[0])
    subject = 'user/' + str(uuid4())
    campaign = 'campaign/' + str(uuid4())
    principal = Principal({'sub': 'service/table', 'token_use': 'service',
        'scope': ['gm-agents:run'], 'campaigns': {campaign: 'gm'}, 'exp': 1001})

    class Membership:
        async def role(self, sub, campaign_ref):
            # Emulate a valid remote response completing after JWT expiry.
            clock[0] = 1002.0
            return 'gm'

    bridge = object.__new__(TableBridge)
    bridge.s = SimpleNamespace(membership=Membership())

    async def context(_):
        return {'campaign_ref': campaign, 'universe_ref': 'codex:universe/demo',
            'edition_id': 'srd-5.2', 'gm_type': 'ai', 'session': {'state': 'running'},
            'participants': []}

    bridge.context = context
    with pytest.raises(Unauthorized):
        asyncio.run(bridge.authorize(principal, str(uuid4()), subject, need_gm=True))


def test_new_authorized_roster_member_is_absent_from_frozen_session(tmp_path):
    """Design probe: current hub authority cannot admit a PJ absent at creation."""
    from rpg_gm_agents.errors import NotFound
    from rpg_gm_agents.turns import TurnRequest
    from tests.support.env import Env

    env = Env(tmp_path)
    sid = env.create_session(character_refs=['characters:character/' + env.pc]).json()['id']
    # The API delegates current roster authorization before calling start;
    # even an authorized actor cannot pass its older persisted character_ids.
    request = TurnRequest(sid, 'characters:character/' + env.pc2, 'Borin',
        'Hello', 'fr', 'ai_gm', str(uuid4()), str(uuid4()))
    with pytest.raises(NotFound):
        env.client.portal.call(env.services.turns.start, request, 'player')
    assert not env.provider.requests


def test_roster_reassignment_during_character_lookup_cannot_authorize(monkeypatch):
    """A fresh ficha must not authorize a character removed during that lookup."""
    from rpg_gm_agents.errors import GMError
    from rpg_gm_agents.mcp_clients.backend import ToolResult
    import time

    subject = 'user/' + str(uuid4())
    campaign = 'campaign/' + str(uuid4())
    actor = 'characters:character/' + str(uuid4())
    context = {'campaign_ref': campaign, 'universe_ref': 'codex:universe/demo',
        'edition_id': 'srd-5.2', 'gm_type': 'ai', 'session': {'state': 'running'},
        'participants': [{'role': 'player', 'user_id': subject, 'character_ref': actor}]}
    principal = Principal({'sub': 'service/table', 'token_use': 'service',
        'scope': ['gm-agents:run'], 'campaigns': {campaign: 'gm'}, 'exp': int(time.time()) + 60})

    class Membership:
        async def role(self, sub, campaign_ref):
            return 'gm' if sub == 'service/table' else 'player'

    class Registry:
        async def call(self, *args):
            context['participants'] = []
            return ToolResult(ok=True, data={'id': actor.removeprefix('characters:'),
                'owner_sub': subject, 'campaign_ref': campaign, 'edition_id': 'srd-5.2',
                'universe_ref': 'codex:universe/demo', 'name': 'Actor'})

    bridge = object.__new__(TableBridge)
    bridge.s = SimpleNamespace(membership=Membership(), registry=Registry())

    async def read_context(_):
        import copy
        return copy.deepcopy(context)

    bridge.context = read_context
    with pytest.raises(GMError):
        asyncio.run(bridge.authorize(principal, str(uuid4()), subject, actor_ref=actor, mode='ai_gm'))


def test_roster_swap_during_character_lookup_is_caught_by_the_stamp_check():
    """The subject stays a participant, so only the final stamp comparison can notice the reassignment."""
    from rpg_gm_agents.errors import GMError
    from rpg_gm_agents.mcp_clients.backend import ToolResult
    import time

    subject, other = 'user/' + str(uuid4()), 'user/' + str(uuid4())
    campaign = 'campaign/' + str(uuid4())
    actor, actor2 = ('characters:character/' + str(uuid4()) for _ in range(2))
    context = {'campaign_ref': campaign, 'universe_ref': 'codex:universe/demo',
        'edition_id': 'srd-5.2', 'gm_type': 'ai', 'session': {'state': 'running'},
        'participants': [{'role': 'player', 'user_id': subject, 'character_ref': actor},
                         {'role': 'player', 'user_id': other, 'character_ref': actor2}]}
    principal = Principal({'sub': 'service/table', 'token_use': 'service',
        'scope': ['gm-agents:run'], 'campaigns': {campaign: 'gm'}, 'exp': int(time.time()) + 60})

    class Membership:
        async def role(self, sub, campaign_ref):
            return 'gm' if sub == 'service/table' else 'player'

    class Registry:
        async def call(self, *args):  # the roster swaps the two characters while the sheet is being read
            context['participants'] = [{'role': 'player', 'user_id': subject, 'character_ref': actor2},
                                       {'role': 'player', 'user_id': other, 'character_ref': actor}]
            return ToolResult(ok=True, data={'id': actor.removeprefix('characters:'),
                'owner_sub': subject, 'campaign_ref': campaign, 'edition_id': 'srd-5.2',
                'universe_ref': 'codex:universe/demo', 'name': 'Actor'})

    bridge = object.__new__(TableBridge)
    bridge.s = SimpleNamespace(membership=Membership(), registry=Registry())

    async def read_context(_):
        import copy
        return copy.deepcopy(context)

    bridge.context = read_context
    with pytest.raises(GMError):
        asyncio.run(bridge.authorize(principal, str(uuid4()), subject, actor_ref=actor, mode='ai_gm'))
