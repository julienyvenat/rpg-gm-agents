"""Carte du monde, lot 4 (MO-9, MO-12, MO-13) : le MJ IA note qu'un lieu est entendu (un PNJ en parle) ou visité (le
groupe le traverse). Il passe par la table, comme le MJ humain : la table relaie au codex avec sa délégation et prévient
les écrans ; le MJ IA n'a que la lecture sur le codex."""
import asyncio

import pytest

from rpg_gm_agents.errors import GMError, UpstreamUnavailable
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext, ToolRegistry
from rpg_gm_agents.table_dice import register_rules_tools
from tests.test_table_mode import TABLE, linked
from tests.test_table_rules import RulesTable, player


class PlaceTable(RulesTable):
    def __init__(self, refuse=None):
        super().__init__()
        self.refuse = refuse

    async def call(self, tool, arguments, *, token, request_id):
        if tool != 'set_place_knowledge':
            return await super().call(tool, arguments, token=token, request_id=request_id)
        self.calls.append((tool, dict(arguments), token))
        assert arguments['session_id'] == TABLE
        if self.refuse:
            return ToolResult(False, {'error': {'code': self.refuse}}, self.refuse)
        return ToolResult(True, {'location_id': arguments['location_id'], 'state': arguments['state']})


def setup(refuse=None):
    backend = PlaceTable(refuse)
    table, tokens = linked(backend)
    registry = ToolRegistry({}, tokens)
    register_rules_tools(registry, table)
    return backend, registry, tokens


def call(registry, args, ctx=None):
    return asyncio.run(registry.call('narrator', 'reveal_place', args, ctx or player()))


def test_the_ai_gm_notes_a_heard_then_visited_place_through_the_table():
    backend, registry, tokens = setup()
    heard = call(registry, {'location_id': 'location/ruines-de-karr', 'state': 'heard'})
    assert heard.ok and heard.data == {'location_id': 'location/ruines-de-karr', 'state': 'heard'}
    assert call(registry, {'location_id': 'location/ruines-de-karr', 'state': 'visited'}).data['state'] == 'visited'
    assert [(args['location_id'], args['state']) for _, args, _ in backend.calls] == [
        ('location/ruines-de-karr', 'heard'), ('location/ruines-de-karr', 'visited')]
    # Commande du MJ : jeton table:state + table:write, jamais un accès en écriture au codex.
    assert ('rpg-table', ('table:state', 'table:write'), 'gm') in tokens.requests


def test_the_ai_gm_cannot_forget_a_place_nor_name_anything_else():
    backend, registry, _ = setup()
    for args in ({'location_id': 'location/x', 'state': 'none'}, {'location_id': 'location/x', 'state': 'secret'},
                 {'location_id': 'npc/mara', 'state': 'heard'}, {'location_id': 'location/../x', 'state': 'heard'},
                 {'state': 'heard'}):
        try:
            result = call(registry, args)
        except GMError:
            continue
        assert not result.ok and result.error_code == 'validation_error', args  # refusé par le schéma de l'outil
    assert backend.calls == []


def test_before_a_human_gm_the_ai_does_not_reveal_places():
    backend, registry, _ = setup()
    gm = CallContext(view='gm', session_id='gm-session', turn_id='turn-1', lang='fr')
    with pytest.raises(GMError) as refused:
        call(registry, {'location_id': 'location/ruines', 'state': 'heard'}, gm)
    assert refused.value.reason == 'place_change_not_allowed' and backend.calls == []


def test_a_table_refusal_keeps_its_code():
    _, registry, _ = setup(refuse='validation_error')
    with pytest.raises(UpstreamUnavailable) as refused:
        call(registry, {'location_id': 'location/repaire', 'state': 'heard'})
    assert refused.value.reason == 'validation_error'
