"""Dessin et pointeur partagé, lot 3 : le MJ IA pointe sur la carte en racontant (DP-10) et lit les dessins épinglés
des joueurs (DP-11), par la table comme le MJ humain.

MJ IA scripté : les outils sont appelés comme le modèle les appellerait, contre une table double qui rend ce que rend
rpg-table (voir `rpg-table/docs/drawing.md`)."""
import asyncio

import pytest

from rpg_gm_agents.errors import GMError
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext, ToolRegistry
from rpg_gm_agents.table_dice import READS, register_rules_tools
from tests.test_table_mode import TABLE, linked
from tests.test_table_rules import RulesTable, player

ARROW = {'drawing_id': 'a1', 'shape': 'arrow', 'points': [{'x': 8.5, 'y': 5.5}, {'x': 12.2, 'y': 6.7}],
         'cells': [[8, 5], [12, 6]], 'color': '#ff9a1f', 'pinned': True, 'visibility': 'shared',
         'author': {'sub': 'user/alice', 'role': 'player', 'character_ref': 'characters:character/lyra',
                    'name': {'fr': 'Lyra'}}}


class DrawingTable(RulesTable):
    """Table double: the players' pinned plan and the pointer signal."""

    async def call(self, tool, arguments, *, token, request_id):
        if tool not in ('point_on_map', 'get_pinned_drawings'):
            return await super().call(tool, arguments, token=token, request_id=request_id)
        self.calls.append((tool, dict(arguments)))
        assert arguments['session_id'] == TABLE
        if tool == 'get_pinned_drawings':
            return ToolResult(True, {'items': [ARROW]})
        if arguments.get('wall_id') == 'hidden-passage':
            return ToolResult(False, {'error': {'code': 'not_found'}}, 'not_found')
        point = {'x': 10, 'y': 6} if 'wall_id' in arguments else {k: arguments[k] for k in ('x', 'y')}
        return ToolResult(True, {'author_sub': 'service/gm-agents', 'color': '#3d6bff'} | point)


def setup():
    backend = DrawingTable()
    table, tokens = linked(backend)
    registry = ToolRegistry({}, tokens)
    register_rules_tools(registry, table)
    return backend, registry


def call(registry, name, args, ctx=None):
    return asyncio.run(registry.call('narrator', name, args, ctx or player()))


def test_the_ai_gm_points_at_a_door_while_narrating_and_reads_the_players_arrow():
    backend, registry = setup()
    shown = call(registry, 'point_on_map', {'wall_id': 'gate'})
    assert shown.ok and (shown.data['x'], shown.data['y']) == (10, 6)
    assert call(registry, 'point_on_map', {'x': 4.5, 'y': 2}).ok
    assert [args for tool, args in backend.calls if tool == 'point_on_map'] == [
        {'session_id': TABLE, 'wall_id': 'gate'}, {'session_id': TABLE, 'x': 4.5, 'y': 2}]
    plan = call(registry, 'pinned_drawings', {})
    assert plan.ok and plan.data['items'] == [ARROW]  # author, shape and cells as the table gives them
    assert 'get_pinned_drawings' in READS  # a read: table:read only


def test_a_point_needs_a_place_and_a_refusal_keeps_its_code():
    backend, registry = setup()
    for args in ({}, {'x': 2}, {'x': 2, 'y': 2, 'wall_id': 'gate'}):
        with pytest.raises(GMError):
            call(registry, 'point_on_map', args)
    with pytest.raises(GMError) as secret:
        call(registry, 'point_on_map', {'wall_id': 'hidden-passage'})
    assert secret.value.reason == 'not_found'


def test_in_a_human_gm_consultation_the_ai_reads_the_plan_but_never_points():
    backend, registry = setup()
    gm = CallContext(view='gm', session_id='gm-session', turn_id='turn-1', lang='fr')
    assert call(registry, 'pinned_drawings', {}, gm).ok
    with pytest.raises(GMError) as refused:
        call(registry, 'point_on_map', {'wall_id': 'gate'}, gm)
    assert refused.value.reason == 'pointer_not_allowed'
    assert [tool for tool, _ in backend.calls] == ['get_pinned_drawings']
