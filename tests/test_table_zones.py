"""The AI GM places, corrects and applies zones of effect, and sets hidden traps, through the table (CDC Zones d'effet,
lot 6, ZE-18): the same table tools and rights as the human GM, a retried turn never places or applies twice."""
import asyncio
import uuid

import pytest

from rpg_gm_agents.errors import GMError
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext, ToolRegistry
from rpg_gm_agents.table_dice import register_rules_tools
from tests.test_table_mode import TABLE, linked
from tests.test_table_rules import RulesTable, player

DRAGON, HERO, ALLY = ('token/' + str(uuid.uuid4()) for _ in range(3))
ZONE = 'zone/' + str(uuid.uuid4())
BREATH = {'shape': 'cone', 'size_feet': 30, 'origin': {'x': 5, 'y': 5}, 'direction': {'x': 1, 'y': 0}}


class ZoneTable(RulesTable):
    """Table double for the zone tools: checks, placements and idempotent receipts as the table's MCP returns them."""

    def __init__(self):
        super().__init__()
        self.zones, self.placements = {}, {}

    def view(self, ident, status, arguments, **extra):
        return {'id': ident, 'placement_id': arguments.get('placement_id'), 'status': status, 'user': arguments.get('user'),
                'spell': arguments.get('spell'), 'label': arguments.get('label'), 'template': arguments.get('template'),
                'check': {'status': 'checked', 'in_range': True, 'touched': [HERO, ALLY], 'cells': [[5, 5]]},
                'targets': None, 'outcome': None, **extra}

    async def call(self, tool, arguments, *, token, request_id):
        if tool not in ('zone_catalog', 'list_zones', 'check_zone', 'place_zone', 'apply_zone', 'cancel_zone', 'move_zone',
                        'end_zone', 'reveal_zone'):
            return await super().call(tool, arguments, token=token, request_id=request_id)
        self.calls.append((tool, dict(arguments)))
        assert arguments['session_id'] == TABLE
        if tool == 'zone_catalog':
            return ToolResult(True, {'available': True, 'coverage_threshold': 0.4, 'grid': {'snap': True},
                                     'shapes': {'cone': {'geometry': 'cone', 'label': 'Cône', 'width_ratio': 1}}})
        if tool == 'list_zones':
            return ToolResult(True, {'items': list(self.zones.values())})
        if tool == 'check_zone':
            return ToolResult(True, {'status': 'checked', 'in_range': True, 'touched': [HERO, ALLY], 'cells': [[5, 5]] * 3,
                                     'coverage_threshold': 0.4, 'fallback': None, 'range_feet': None, 'template': arguments['template']})
        if arguments['operation_id'] in self.receipts:
            return ToolResult(True, self.receipts[arguments['operation_id']])
        if tool == 'place_zone':
            effect = arguments.get('effect')
            durable = {'visibility': 'hidden' if arguments.get('hidden') else 'public', 'triggers': (effect or {}).get('triggers'),
                       'armed': True, 'effect': effect, 'hits': {}} if effect or arguments.get('hidden') else None
            receipt = self.view(ZONE, 'active' if effect else 'pending', arguments, durable=durable)
            self.zones[ZONE] = receipt
        elif tool == 'apply_zone':
            if arguments['expected_version'] != self.version:
                return ToolResult(False, {'error': {'code': 'conflict'}}, 'conflict')
            self.version += 1
            receipt = self.zones[arguments['zone_id']] | {'status': 'applied', 'targets': arguments['targets'], 'outcome': 'effects',
                       'rules': {'outcome': 'effects', 'effects': [{'brick': 'outcome.damage', 'creature': t, 'total': 12}
                                                                   for t in arguments['targets']]},
                       'applied': [{'brick': 'outcome.damage', 'creature': t, 'total': 12} for t in arguments['targets']]}
        elif tool == 'reveal_zone':
            receipt = self.zones[arguments['zone_id']] | {'durable': {'visibility': 'revealed', 'revealed': {'reason': arguments['reason']}}}
        else:
            receipt = self.zones[arguments['zone_id']] | {'status': {'cancel_zone': 'cancelled', 'end_zone': 'ended'}.get(tool, 'active')}
        self.receipts[arguments['operation_id']] = receipt
        return ToolResult(True, receipt)


def setup():
    backend = ZoneTable()
    table, tokens = linked(backend)
    registry = ToolRegistry({}, tokens)
    register_rules_tools(registry, table)
    return backend, registry, tokens


def call(registry, role, name, args, ctx=None):
    return asyncio.run(registry.call(role, name, args, ctx or player()))


def test_the_ai_gm_checks_places_corrects_and_applies_a_breath_once_per_turn():
    """Acceptation (ZE-18) : le MJ IA place le souffle, lit les créatures touchées, retire l'allié et applique."""
    backend, registry, tokens = setup()
    shapes = call(registry, 'arbiter', 'zone_shapes', {}).data
    assert shapes['shapes'] == {'cone': {'geometry': 'cone', 'label': 'Cône'}}
    args = {'template': BREATH, 'user': DRAGON, 'label': 'Souffle de feu'}
    checked = call(registry, 'arbiter', 'check_zone', args).data
    assert checked['in_range'] is True and checked['touched'] == [HERO, ALLY] and 'cells' not in checked
    placed = call(registry, 'arbiter', 'place_zone', args).data
    assert placed['id'] == ZONE and placed['status'] == 'pending' and placed['touched'] == [HERO, ALLY]
    [check] = [a for t, a in backend.calls if t == 'check_zone']
    [place] = [a for t, a in backend.calls if t == 'place_zone']
    assert check['placement_id'] == place['placement_id']  # the check and the placement are the same template
    assert place['user'] == DRAGON and place['template'] == BREATH and place['lang'] == 'fr' and 'operation_id' not in check
    assert ('rpg-table', ('table:state', 'table:write'), 'gm') in tokens.requests
    applied = call(registry, 'arbiter', 'apply_zone', {'zone_id': ZONE, 'targets': [HERO]}).data
    assert applied['status'] == 'applied' and applied['targets'] == [HERO]
    assert applied['rules']['applied'] == [{'brick': 'outcome.damage', 'creature': HERO, 'total': 12}]
    [sent] = [a for t, a in backend.calls if t == 'apply_zone']
    assert sent['expected_version'] == 5 and sent['targets'] == [HERO] and sent['confirm_consumption'] is False
    backend.version += 1  # the table changed before the turn was retried
    assert call(registry, 'arbiter', 'apply_zone', {'zone_id': ZONE, 'targets': [HERO]}).data == applied
    assert call(registry, 'arbiter', 'place_zone', args).data == placed
    assert len([t for t, _ in backend.calls if t in ('apply_zone', 'place_zone')]) == 4  # same operation ids: same receipts
    assert len({a['operation_id'] for t, a in backend.calls if t == 'apply_zone'}) == 1


def test_the_ai_gm_sets_a_hidden_trap_and_reveals_it():
    backend, registry, _ = setup()
    trap = {'template': {'shape': 'sphere', 'size_feet': 5, 'origin': {'x': 8, 'y': 8}}, 'label': 'Piège à gaz', 'hidden': True,
            'effect': {'triggers': ['enter'], 'save': {'ability': 'con', 'dc': 13}, 'condition': 'condition/poisoned'}}
    placed = call(registry, 'arbiter', 'place_zone', trap).data
    assert placed['status'] == 'active' and placed['durable']['visibility'] == 'hidden' and 'effect' not in placed['durable']
    [sent] = [a for t, a in backend.calls if t == 'place_zone']
    assert sent['hidden'] is True and sent['effect'] == trap['effect']
    listed = call(registry, 'narrator', 'list_zones', {'status': 'active'}).data
    assert [z['id'] for z in listed['items']] == [ZONE] and listed['items'][0]['durable']['visibility'] == 'hidden'
    revealed = call(registry, 'narrator', 'reveal_zone', {'zone_id': ZONE, 'reason': 'discovered'}).data
    assert revealed['durable']['visibility'] == 'revealed'
    ended = call(registry, 'arbiter', 'end_zone', {'zone_id': ZONE}).data
    assert ended['status'] == 'ended'
    assert 'reveal_zone' not in [d.name for d in registry.tools_for('arbiter')]


def test_a_human_gm_consultation_cannot_change_zones():
    backend, registry, _ = setup()
    consult = CallContext(view='gm', session_id='gm-session', turn_id='consult-1')
    for role, name, args in (('arbiter', 'check_zone', {'template': BREATH}), ('arbiter', 'place_zone', {'template': BREATH}),
                             ('arbiter', 'apply_zone', {'zone_id': ZONE, 'targets': []}), ('arbiter', 'cancel_zone', {'zone_id': ZONE}),
                             ('arbiter', 'move_zone', {'zone_id': ZONE, 'template': BREATH}), ('arbiter', 'end_zone', {'zone_id': ZONE}),
                             ('narrator', 'reveal_zone', {'zone_id': ZONE})):
        with pytest.raises(GMError):
            call(registry, role, name, args, consult)
    assert not [t for t, _ in backend.calls if t != 'get_table_state']
    # Reading stays allowed: the human GM's consultation may see the zones.
    assert call(registry, 'narrator', 'list_zones', {}, consult).data == {'items': []}


def test_two_traps_placed_in_one_turn_get_their_own_placement():
    backend, registry, _ = setup()
    for x in (2, 9):
        call(registry, 'arbiter', 'place_zone', {'template': {'shape': 'sphere', 'size_feet': 5, 'origin': {'x': x, 'y': 2}},
                                                 'hidden': True, 'effect': {'triggers': ['enter']}})
    placements = [a['placement_id'] for t, a in backend.calls if t == 'place_zone']
    assert len(set(placements)) == 2
