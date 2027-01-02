"""Butin et commerce, BU-19 : le MJ IA joue le marchand. Le narrateur ouvre l'étal, répond (autre prix, refus, stock caché
montré) et le ferme, par la table comme le MJ humain ; l'arbitre n'a aucun outil du marché.

MJ IA scripté : les outils sont appelés comme le modèle les appellerait, contre une table double qui rend ce que rend
rpg-table (voir `rpg-table/docs/market.md`)."""
import asyncio

import pytest

from rpg_gm_agents.errors import GMError
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext, ToolRegistry
from rpg_gm_agents.table_dice import READS, register_rules_tools
from tests.test_table_mode import TABLE, linked
from tests.test_table_rules import RulesTable, player

STALL = 'b9c1e2f4-5a6b-4c7d-8e9f-0a1b2c3d4e5f'
LINE = 'line-0a1b2c3d'
MARKET_TOOLS = ('market_stalls', 'open_market_stall', 'answer_market', 'close_market_stall')
WRITES = ('open_market_stall', 'answer_market', 'close_market_stall')
# La vue du MJ : stock caché et difficulté du marchandage, jamais dits aux joueurs.
VIEW = {'items': [{'stall_id': 'market-stall/' + STALL, 'status': 'open', 'haggle_dc': 14,
                   'stock': [{'line_id': LINE, 'name': 'Épée longue', 'price_cp': 1500, 'hidden': False},
                             {'line_id': 'line-ffffffff', 'name': 'Anneau scellé', 'price_cp': 9000, 'hidden': True}]}]}


class MarketTable(RulesTable):
    """Table double : l'étal, ses réponses, et le refus d'un étal fermé."""

    def __init__(self):
        super().__init__()
        self.closed = False

    async def call(self, tool, arguments, *, token, request_id):
        if tool not in ('list_market_stalls', *WRITES):
            return await super().call(tool, arguments, token=token, request_id=request_id)
        self.calls.append((tool, dict(arguments)))
        assert arguments['session_id'] == TABLE
        if tool == 'list_market_stalls':
            return ToolResult(True, VIEW)
        if tool != 'open_market_stall' and self.closed:
            return ToolResult(False, {'error': {'code': 'market_closed'}}, 'market_closed')
        if tool == 'answer_market' and arguments.get('line_id') == 'line-deadbeef':
            return ToolResult(False, {'error': {'code': 'not_found'}}, 'not_found')
        if tool == 'open_market_stall':
            return ToolResult(True, {'stall_id': 'market-stall/' + STALL, 'status': 'open'})
        return ToolResult(True, {'stall_id': arguments['stall_id'], 'status': 'closed' if tool == 'close_market_stall' else 'open'})


def setup():
    backend = MarketTable()
    table, tokens = linked(backend)
    registry = ToolRegistry({}, tokens)
    register_rules_tools(registry, table)
    return backend, registry


def call(registry, name, args, ctx=None, role='narrator'):
    return asyncio.run(registry.call(role, name, args, ctx or player()))


def rejected(registry, name, args):
    """Refused before the table: by the tool's schema (a failed result) or by the tool itself (a GMError)."""
    try:
        result = call(registry, name, args)
    except GMError:
        return True
    return not result.ok


def sent(backend, tool):
    return [args for name, args in backend.calls if name == tool]


def test_only_the_narrator_gets_the_market_tools():
    _, registry = setup()
    assert set(MARKET_TOOLS) <= {tool.name for tool in registry.tools_for('narrator')}
    assert not set(MARKET_TOOLS) & {tool.name for tool in registry.tools_for('arbiter')}
    refused = call(registry, 'open_market_stall', {'merchant': {'name': 'Ilsa'}}, role='arbiter')
    assert not refused.ok and refused.error_code == 'tool_not_allowed'


def test_the_narrator_opens_a_stall_with_a_stable_operation_and_a_replayed_turn_opens_none_more():
    backend, registry = setup()
    merchant = {'name': 'Ilsa la forgeronne', 'kind': 'blacksmith', 'settlement': 'village',
                'stock': [{'name': 'Anneau scellé', 'price': {'gp': 90}, 'quantity': 1, 'hidden': True}], 'haggle_dc': 14}
    opened = call(registry, 'open_market_stall', {'merchant': merchant})
    assert opened.ok and opened.data['stall_id'] == 'market-stall/' + STALL
    call(registry, 'open_market_stall', {'merchant': merchant})  # le même tour, rejoué
    call(registry, 'open_market_stall', {'element_id': 'prepared/ilsa'}, player('turn-2'))
    first, replay, prepared = sent(backend, 'open_market_stall')
    assert first['merchant'] == merchant and first['session_id'] == TABLE and first['lang'] == 'fr'
    assert first['operation_id'] == replay['operation_id'] != prepared['operation_id']
    assert prepared['element_id'] == 'prepared/ilsa' and 'merchant' not in prepared
    call(registry, 'open_market_stall', {'merchant': merchant}, player('turn-2'))  # même contenu, autre tour
    assert sent(backend, 'open_market_stall')[-1]['operation_id'] != first['operation_id']


def test_the_stall_id_as_the_table_returns_it_is_accepted_and_sent_bare():
    backend, registry = setup()
    opened = call(registry, 'open_market_stall', {'element_id': 'prepared/ilsa'})
    given = opened.data['stall_id']  # exactement tel que l'ouverture l'a rendu
    assert given == 'market-stall/' + STALL
    assert call(registry, 'answer_market', {'stall_id': given, 'line_id': LINE, 'price_cp': 1200}).ok
    assert call(registry, 'close_market_stall', {'stall_id': given}).ok
    assert sent(backend, 'answer_market')[0]['stall_id'] == STALL and sent(backend, 'close_market_stall')[0]['stall_id'] == STALL


def test_an_open_needs_one_merchant_and_a_valid_prepared_id():
    backend, registry = setup()
    for args in ({}, {'element_id': 'prepared/ilsa', 'merchant': {'name': 'Ilsa'}}, {'element_id': 'ilsa'}, {'merchant': 'Ilsa'}):
        assert rejected(registry, 'open_market_stall', args), args
    assert sent(backend, 'open_market_stall') == []


def test_the_merchant_answers_another_price_a_refusal_and_a_shown_stock_then_closes():
    backend, registry = setup()
    assert call(registry, 'answer_market', {'stall_id': STALL, 'line_id': LINE, 'price_cp': 1200}).ok
    assert call(registry, 'answer_market', {'stall_id': STALL, 'line_id': LINE, 'refused': True}).ok
    assert call(registry, 'answer_market', {'stall_id': STALL, 'line_id': 'line-ffffffff', 'hidden': False}).ok
    assert call(registry, 'answer_market', {'stall_id': STALL, 'item_id': 'party-item/' + STALL, 'price_cp': 40}).ok
    assert call(registry, 'close_market_stall', {'stall_id': STALL}).ok
    assert sent(backend, 'answer_market') == [
        {'session_id': TABLE, 'stall_id': STALL, 'line_id': LINE, 'price_cp': 1200},
        {'session_id': TABLE, 'stall_id': STALL, 'line_id': LINE, 'refused': True},
        {'session_id': TABLE, 'stall_id': STALL, 'line_id': 'line-ffffffff', 'hidden': False},
        {'session_id': TABLE, 'stall_id': STALL, 'item_id': 'party-item/' + STALL, 'price_cp': 40}]
    assert sent(backend, 'close_market_stall') == [{'session_id': TABLE, 'stall_id': STALL}]


def test_an_answer_needs_a_target_and_a_known_shape():
    backend, registry = setup()
    for args in ({'stall_id': STALL}, {'stall_id': STALL, 'line_id': LINE, 'item_id': 'party-item/' + STALL},
                 {'stall_id': STALL, 'line_id': 'cheap', 'price_cp': 5}, {'stall_id': STALL, 'line_id': LINE, 'price_cp': -1},
                 {'stall_id': 'x', 'line_id': LINE, 'price_cp': 5}, {'stall_id': STALL, 'line_id': LINE}):
        assert rejected(registry, 'answer_market', args), args
    assert sent(backend, 'answer_market') == []


def test_a_refusal_of_the_table_keeps_its_code():
    backend, registry = setup()
    backend.closed = True
    for tool, args in (('answer_market', {'stall_id': STALL, 'line_id': LINE, 'price_cp': 1}), ('close_market_stall', {'stall_id': STALL})):
        with pytest.raises(GMError) as refused:
            call(registry, tool, args)
        assert refused.value.reason == 'market_closed'
    backend.closed = False
    with pytest.raises(GMError) as unknown:
        call(registry, 'answer_market', {'stall_id': STALL, 'line_id': 'line-deadbeef', 'price_cp': 1})
    assert unknown.value.reason == 'not_found'


def test_in_front_of_a_human_gm_the_writes_are_refused_and_nothing_is_sent_but_the_read_stays():
    backend, registry = setup()
    gm = CallContext(view='gm', session_id='gm-session', turn_id='turn-1', lang='fr')
    for tool, args in (('open_market_stall', {'merchant': {'name': 'Ilsa'}}),
                       ('answer_market', {'stall_id': STALL, 'line_id': LINE, 'price_cp': 1}),
                       ('close_market_stall', {'stall_id': STALL})):
        with pytest.raises(GMError) as refused:
            call(registry, tool, args, gm)
        assert refused.value.reason == 'market_gm_only'
    assert call(registry, 'market_stalls', {}, gm).ok
    assert [name for name, _ in backend.calls] == ['list_market_stalls']
    assert 'list_market_stalls' in READS  # une lecture : table:read seulement


def test_without_a_linked_table_nothing_is_sent():
    backend = MarketTable()
    table, tokens = linked(backend, provider='fake')  # sans liaison, une partie de démonstration joue sans table
    registry = ToolRegistry({}, tokens)
    register_rules_tools(registry, table)
    lost = CallContext(view='player', session_id='other-session', turn_id='turn-1', lang='fr')
    for tool, args in (('market_stalls', {}), ('open_market_stall', {'merchant': {'name': 'Ilsa'}}),
                       ('answer_market', {'stall_id': STALL, 'line_id': LINE, 'price_cp': 1}),
                       ('close_market_stall', {'stall_id': STALL})):
        assert call(registry, tool, args, lost).data['reason'] == 'no_table_binding'
    assert backend.calls == []


def test_the_descriptions_tell_the_model_never_to_say_the_dc_or_an_unshown_stock():
    _, registry = setup()
    texts = {tool.name: tool.description for tool in registry.tools_for('narrator') if tool.name in MARKET_TOOLS}
    assert set(texts) == set(MARKET_TOOLS)
    for name in ('market_stalls', 'open_market_stall'):
        assert 'haggle_dc' in texts[name] and 'stock' in texts[name].lower()
