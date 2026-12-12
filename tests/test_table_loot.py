"""Butin, lot 2 (CDC « Butin, inventaire de groupe et commerce » v1.0, BU-8, BU-9 ; §13) : le MJ IA distribue le butin
préparé de la scène et le butin qu'il improvise. Codex et rpg-characters simulés au contrat de leurs PR du lot 0 et 2."""
import asyncio
import copy
import json

import pytest

from rpg_gm_agents.errors import GMError
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext
from rpg_gm_agents.table_loot import register_loot_tools
from rpg_gm_agents.table_scenes import TableScenes
from rpg_gm_agents.testing.world import World
from tests.test_hidden_rolls import linked
from tests.test_table_scenes import FakeSceneTable

AMBUSH = {'id': 'prepared/dock-loot-ambush', 'owner_id': 'scene/dock', 'kind': 'loot', 'key': 'encounter/ambush',
          'status': 'ready', 'improvised': False,
          'data': {'title': {'fr': 'Bourse du chef', 'en': "Chief's purse"}, 'discovery': {'fr': 'Sur le chef gobelin'},
                   'items': [{'ref': 'rules:equipment/rope-hempen', 'quantity': 1, 'identified': True},
                             {'name': {'fr': 'Fiole trouble'}, 'quantity': 1, 'identified': False,
                              'properties': {'POTION_SECRETE': True, 'on_use': {'consumable': True}}}],
                   'coins': {'gp': 12}}}


class FakeInventory:
    """rpg-characters : `prepare_loot` idempotent par operation_id (même corps : même butin ; autre corps : 409)."""

    def __init__(self):
        self.loots, self.ops, self.shared = [], {}, []

    def __call__(self, tool, args, token):
        if tool == 'get_party_inventory':
            return {'loots': copy.deepcopy(self.loots), 'bag': [], 'purse': {}}
        if tool == 'prepare_loot':
            body = {k: v for k, v in args.items() if k != 'lang'}
            known = self.ops.get(args['operation_id'])
            if known is not None:
                if known[0] != body:
                    return ToolResult(False, {'error': {'code': 'operation_conflict'}}, 'operation_conflict')
                return known[1]
            loot = {'id': f'loot/00000000-0000-4000-8000-{len(self.loots):012d}', 'title': args['title'],
                    'status': args['status'], 'source_ref': args.get('source_ref'), 'items': args['items'],
                    'coins': args['coins']}
            self.loots.append(loot)
            self.ops[args['operation_id']] = (body, loot)
            return loot
        if tool == 'share_loot':
            self.shared.append(args)
            return {'moved': 2}
        return ToolResult(False, {'error': {'code': 'not_found'}}, 'not_found')


class FakeLootTable(FakeSceneTable):
    def __init__(self, *, down=False):
        super().__init__()
        # True : toujours en panne ; un entier n : les n premiers appels échouent (coupure)
        self.failures = float('inf') if down is True else int(down)

    async def call(self, tool, arguments, *, token, request_id):
        if tool != 'improvise_loot':
            return await super().call(tool, arguments, token=token, request_id=request_id)
        self.calls.append((tool, dict(arguments)))
        if self.failures > 0:
            self.failures -= 1
            return ToolResult(False, {'error': {'code': 'service_unavailable'}}, 'service_unavailable')
        receipt = self.scene_receipts.setdefault(arguments['operation_id'], {
            'operation_id': arguments['operation_id'], 'scene_id': 'scene/dock',
            'element_id': 'prepared/dock-loot-' + arguments['operation_id'][:8]})
        return ToolResult(True, receipt)


def loot_world(down=False):
    world = World()
    inventory, backend = FakeInventory(), FakeLootTable(down=down)
    codex = []

    def codex_handler(tool, args, token):
        codex.append((tool, dict(args), token))
        if tool == 'list_prepared_elements':
            items = [AMBUSH] if args.get('owner_id') == 'scene/dock' and args.get('kind') == 'loot' else []
            return {'items': copy.deepcopy(items), 'total': len(items)}
        return {'items': [], 'total': 0}
    world.registry._backends['codex'] = CallableBackend(codex_handler)
    world.registry._backends['characters'] = CallableBackend(inventory)
    table, tokens = linked(backend)
    register_loot_tools(world.registry, TableScenes(table))
    ctx = CallContext(view='player', session_id='gm-session', turn_id='turn-1', lang='fr', character_ids=frozenset(),
                      edition_id='dnd5e-srd-5.2.1', campaign_ref=world.campaign_ref, universe_ref='codex:universe/aria')
    return world, inventory, backend, codex, ctx


def call(world, name, args, ctx):
    return asyncio.run(world.registry.call('narrator', name, args, ctx))


def test_the_ai_gm_reads_the_scene_loot_without_hidden_properties_and_gives_it_once():
    world, inventory, backend, codex, ctx = loot_world()
    listed = call(world, 'list_scene_loot', {}, ctx)
    assert listed.ok, listed
    loot = listed.data['loot'][0]
    assert loot['id'] == AMBUSH['id'] and loot['title'] == 'Bourse du chef' and loot['source'] == 'encounter/ambush'
    assert loot['discovery'] == 'Sur le chef gobelin' and not loot['given']
    assert loot['items'][1] == {'name': 'Fiole trouble', 'quantity': 1, 'unknown': True}
    assert 'POTION_SECRETE' not in json.dumps(listed.data)  # propriétés d'un objet inconnu : jamais montrées au modèle
    read = next(args for tool, args, _ in codex if tool == 'list_prepared_elements')
    assert read['campaign_ref'] == world.campaign_ref and read['universe_id'] == 'universe/aria'

    given = call(world, 'give_prepared_loot', {'element_id': AMBUSH['id']}, ctx)
    assert given.ok and given.data['applied'] and given.data['loot_id'].startswith('loot/')
    created = inventory.loots[0]
    assert created['status'] == 'found' and created['source_ref'] == 'codex:' + AMBUSH['id']
    assert created['title'] == 'Bourse du chef' and created['coins'] == {'gp': 12}
    assert created['items'][1] == {'name': 'Fiole trouble', 'quantity': 1, 'identified': False,
                                   'properties': {'POTION_SECRETE': True, 'on_use': {'consumable': True}}}
    assert 'POTION_SECRETE' not in json.dumps(given.data)
    # Un tour relancé, un autre tour, une coupure : le même butin n'est jamais donné deux fois.
    again = call(world, 'give_prepared_loot', {'element_id': AMBUSH['id']}, ctx)
    later = call(world, 'give_prepared_loot', {'element_id': AMBUSH['id']},
                 CallContext(**{**ctx.__dict__, 'turn_id': 'turn-9'}))
    assert again.data['loot_id'] == later.data['loot_id'] == given.data['loot_id'] and len(inventory.loots) == 1
    assert call(world, 'list_scene_loot', {}, ctx).data['loot'][0]['given']
    # Le créateur a corrigé le butin après coup : il reste donné une fois.
    AMBUSH_EDITED = copy.deepcopy(AMBUSH)
    AMBUSH_EDITED['data']['coins'] = {'gp': 99}
    codex_backend = world.registry._backends['codex']
    original = codex_backend.handler
    codex_backend.handler = lambda tool, args, token: {'items': [copy.deepcopy(AMBUSH_EDITED)], 'total': 1}
    edited = call(world, 'give_prepared_loot', {'element_id': AMBUSH['id']}, ctx)
    assert edited.ok and edited.data == {'applied': False, 'reason': 'already_given'} and len(inventory.loots) == 1
    codex_backend.handler = original
    # Partage : objets au sac commun, pièces à la caisse ; opération stable.
    shared = call(world, 'share_loot', {'loot_id': given.data['loot_id']}, ctx)
    assert shared.ok and inventory.shared[0]['loot'] == given.data['loot_id'].removeprefix('loot/')
    call(world, 'share_loot', {'loot_id': given.data['loot_id']}, ctx)
    assert len({args['operation_id'] for args in inventory.shared}) == 1
    with pytest.raises(GMError):
        call(world, 'give_prepared_loot', {'element_id': 'prepared/unknown'}, ctx)


def test_improvised_loot_is_traced_in_the_campaign_version_then_given_once():
    world, inventory, backend, _, ctx = loot_world()
    args = {'title': 'Bourse du noyé', 'discovery': 'Dans la vase', 'coins': {'gp': 3},
            'items': [{'name': 'Bague ternie', 'identified': False, 'properties': {'charm': 1}}]}
    given = call(world, 'improvise_loot', args, ctx)
    assert given.ok and given.data['traced'] and given.data['applied']
    traced = backend.sent('improvise_loot')[0]
    assert traced['title'] == 'Bourse du noyé' and traced['lang'] == 'fr' and traced['items'][0]['name'] == 'Bague ternie'
    created = inventory.loots[0]
    element = created['source_ref'].removeprefix('codex:')
    assert element.startswith('prepared/dock-loot-') and created['status'] == 'found'
    # Tour relancé : même opération à la table, même butin dans l'inventaire.
    assert call(world, 'improvise_loot', args, ctx).data['loot_id'] == given.data['loot_id'] and len(inventory.loots) == 1
    assert len({a['operation_id'] for a in backend.sent('improvise_loot')}) == 1


def test_improvised_loot_is_still_given_when_the_table_cannot_trace_it():
    world, inventory, backend, _, ctx = loot_world(down=True)
    given = call(world, 'improvise_loot', {'title': 'Bourse', 'coins': {'sp': 4}}, ctx)
    assert given.ok and given.data['applied'] and not given.data['traced']  # jamais de blocage du tour
    assert inventory.loots[0]['source_ref'] is None and inventory.loots[0]['coins'] == {'sp': 4}
    assert call(world, 'improvise_loot', {'title': 'Bourse', 'coins': {'sp': 4}}, ctx).data['loot_id'] == given.data['loot_id']


def test_a_human_gm_consultation_never_gives_loot():
    world, inventory, backend, codex, ctx = loot_world()
    gm = CallContext(view='gm', session_id='gm-session', turn_id='turn-1', lang='fr', campaign_ref=world.campaign_ref)
    for name, args in (('give_prepared_loot', {'element_id': AMBUSH['id']}), ('improvise_loot', {'title': 'x'}),
                       ('list_scene_loot', {})):
        try:
            assert not call(world, name, args, gm).ok
        except GMError as error:
            assert error.reason == 'loot_not_allowed'
    assert not inventory.loots and not backend.sent('improvise_loot')


def test_only_the_narrator_holds_the_loot_tools():
    world, *_ = loot_world()
    for role in ('arbiter', 'router', 'director'):
        assert 'give_prepared_loot' not in [tool.name for tool in world.registry.tools_for(role)]
    assert {'list_scene_loot', 'give_prepared_loot', 'improvise_loot', 'share_loot'} <= {
        tool.name for tool in world.registry.tools_for('narrator')}


@pytest.mark.parametrize('lang, title', [('en', "Chief's purse"), ('fr', 'Bourse du chef')])
def test_loot_is_given_in_the_language_of_the_game(lang, title):
    world, inventory, _, _, ctx = loot_world()
    call(world, 'give_prepared_loot', {'element_id': AMBUSH['id']}, CallContext(**{**ctx.__dict__, 'lang': lang}))
    assert inventory.loots[0]['title'] == title


def test_a_cut_then_a_retry_of_improvised_loot_never_gives_it_twice():
    """La table tombe au premier envoi (le butin est donné sans trace), puis répond au renvoi du même tour : le groupe
    n'a toujours qu'un butin (CDC : une coupure ne duplique jamais un objet)."""
    world, inventory, backend, _, ctx = loot_world(down=1)
    args = {'title': 'Bourse', 'items': [{'name': 'Bague'}]}
    first = call(world, 'improvise_loot', args, ctx)
    assert first.data['applied'] and not first.data['traced']
    again = call(world, 'improvise_loot', args, ctx)
    assert len(inventory.loots) == 1 and again.data == {'applied': False, 'reason': 'already_given', 'traced': True}
