"""Tables aléatoires, lot 2 (CDC « Tables aléatoires » v1.0 : TA-6, TA-7, TA-8 ; §13) : le MJ IA tire hors scénario,
la préparation tire le butin. rpg-rules et le codex sont simulés au contrat de leurs PR du lot 0 (action `roll_table`,
`get_random_table_rules_context`), formes vérifiées contre le vrai moteur (PR #74)."""
import asyncio
import copy
import hashlib
import json
import uuid

import pytest
from sqlmodel import Session, select

from rpg_gm_agents.agents.narrator import SYSTEM, NarrationRequest, Narrator
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.db import MemoryMessage
from rpg_gm_agents.errors import GMError
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.mcp_clients.backend import CallableBackend, ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext
from rpg_gm_agents.memory import SessionMemory
from rpg_gm_agents.random_tables import register_random_table_tools
from rpg_gm_agents.safety import TableSafety
from rpg_gm_agents.table_scenes import TableScenes, register_scene_tools
from rpg_gm_agents.testing.world import World, calls
from tests.test_hidden_rolls import linked
from tests.test_table_scenes import FakeSceneTable

NAMES = {'id': 'codex:random-table/noms-nordiques', 'name': {'fr': 'Noms nordiques', 'en': 'Norse names'},
         'category': 'name', 'origin': 'ai', 'status': 'corrected',
         'rows': [{'id': 'a', 'label': {'fr': 'Hrolf'}, 'weight': 1}, {'id': 'b', 'label': {'fr': 'Sigrun'}, 'weight': 1},
                  {'id': 'c', 'label': {'fr': 'Eydis'}, 'weight': 1}]}
EMPTY = {'id': 'codex:random-table/rumeurs', 'name': {'fr': 'Rumeurs'}, 'category': 'rumor', 'rows': []}
# Lot 4 (TA-9) : lignes marquées de thèmes sensibles (codex, CDC Garde-fous de table).
CAVE = {'id': 'codex:random-table/grotte', 'name': {'fr': 'Grotte'}, 'category': 'encounter',
        'rows': [{'id': 'spiders', 'label': {'fr': 'Araignées géantes'}, 'weight': 3, 'themes': ['spiders-insects']},
                 {'id': 'bats', 'label': {'fr': 'Chauves-souris'}, 'weight': 1}]}
NEST = {'id': 'codex:random-table/nid', 'name': {'fr': 'Nid'}, 'category': 'encounter',
        'rows': [{'id': 'swarm', 'label': {'fr': 'Nuée'}, 'weight': 1, 'themes': ['spiders-insects', 'body-horror']}]}
BASE = {
    'random_table/encounters-forest': {
        'id': 'random_table/encounters-forest', 'name': {'fr': 'Rencontres en forêt'}, 'category': 'encounter',
        'rows': [{'id': 'wolves', 'label': {'fr': 'Loups'}, 'ref': 'monster/wolf', 'weight': 2, 'levels': {'min': 1, 'max': 4}},
                 {'id': 'owlbear', 'label': {'fr': 'Ours-hibou'}, 'ref': 'monster/owlbear', 'weight': 1,
                  'levels': {'min': 5, 'max': 20}}]},
    'random_table/treasure': {
        'id': 'random_table/treasure', 'name': {'fr': 'Trésor selon le niveau du groupe'}, 'category': 'loot',
        'rows': [{'id': 'common', 'label': {'fr': 'Objets courants'}, 'table': 'random_table/magic-items-common', 'weight': 1,
                  'levels': {'min': 1, 'max': 4}},
                 {'id': 'rare', 'label': {'fr': 'Objets rares'}, 'table': 'random_table/magic-items-rare', 'weight': 1,
                  'levels': {'min': 5, 'max': 20}}]},
    'random_table/magic-items-common': {
        'id': 'random_table/magic-items-common', 'name': {'fr': 'Objets magiques courants'}, 'category': 'loot',
        'rows': [{'id': 'potion', 'label': {'fr': 'Potion de soins'}, 'ref': 'magic_item/potion-of-healing', 'weight': 1}]},
    'random_table/magic-items-rare': {
        'id': 'random_table/magic-items-rare', 'name': {'fr': 'Objets magiques rares'}, 'category': 'loot',
        'rows': [{'id': 'ring', 'label': {'fr': 'Anneau de protection'}, 'ref': 'magic_item/ring-of-protection', 'weight': 1}]},
}
CR = {'monster/bandit': 0.125, 'monster/ogre': 2.0, 'monster/young-red-dragon': 10.0}


class FakeRules:
    """Action `roll_table` de rpg-rules (docs/resolution-contract.md, paquet 1.10.0) : lignes écartées par le niveau du
    groupe, dé = somme des poids restants, demandé (`table_roll:<n>`) ou tiré d'une graine, renvois suivis."""

    def __init__(self):
        self.requests = []

    def __call__(self, tool, args, token):
        if tool == 'resolve_action':
            self.requests.append(copy.deepcopy(args))
            return {'data': self.roll(args['request'])}
        if tool == 'list_random_tables':
            return {'data': {'tables': [{'id': t['id'], 'name': t['name']['fr'], 'category': t['category'],
                                         'rows': len(t['rows'])} for t in BASE.values()
                                        if args.get('category') in (None, t['category'])]}}
        if tool == 'get_entity' and args['type'] == 'monster':
            ref = 'monster/' + args['slug_or_name']
            if ref not in CR:
                return ToolResult(False, {'error': {'code': 'not_found'}}, 'not_found')
            return {'data': {'id': ref, 'data': {'cr_value': CR[ref]}}}
        return ToolResult(False, {'error': {'code': 'not_found'}}, 'not_found')

    def roll(self, request):
        action, rolls = request['action'], {r['id']: r['dice'][0] for r in request.get('rolls') or []}
        assert request['context']['creatures'] and action['kind'] == 'roll_table'
        given = {t['id']: t for t in action.get('tables') or []}
        table = action['table'] if isinstance(action['table'], dict) else BASE[action['table']]
        level = (action.get('party') or {}).get('level')
        lines = set(action.get('lines') or ())
        steps = []
        for step in range(6):
            filtered = [r for r in table['rows'] if 'levels' in r]
            if filtered and level is None:
                return {'outcome': 'gm_referral', 'referral': {'reason': 'insufficient_context', 'missing': ['action.party']}}
            rows = [r for r in table['rows'] if level is None or not r.get('levels')
                    or r['levels']['min'] <= level <= r['levels']['max']]
            rows = [r for r in rows if not lines & set(r.get('themes') or ())]  # lignes des joueurs (lot 4)
            if not rows:
                return {'outcome': 'gm_referral', 'referral': {'reason': 'table_empty' if not table['rows'] else 'table_filtered',
                                                               'table': table['id']}}
            faces = sum(r['weight'] for r in rows)
            if 'seed' in action:
                value = int(hashlib.sha256(f"{action['seed']}:{step}:{table['id']}".encode()).hexdigest(), 16) % faces + 1
            elif f'table_roll:{step}' in rolls:
                value = rolls[f'table_roll:{step}']
            else:
                return {'outcome': 'roll_required', 'rolls': [{'id': f'table_roll:{step}', 'table': table['id'],
                                                               'dice': {'count': 1, 'faces': faces, 'keep': 'single'}}]}
            for row in rows:
                value -= row['weight']
                if value <= 0:
                    break
            result = {'table': table['id'], 'row': row['id'], 'label': row['label']['fr'],
                      **({'ref': row['ref']} if 'ref' in row else {})}
            steps.append({'table': table['id'], 'name': table['name']['fr'], 'die': {'faces': faces}, 'row': result})
            if 'table' not in row:
                break
            table = given.get(row['table']) or BASE[row['table'].removeprefix('rules:')]
        return {'outcome': 'effects', 'effects': [{
            'brick': 'outcome.table_roll', 'table': steps[0]['table'], 'name': steps[0]['name'],
            'category': table['category'], 'mode': 'roll', 'steps': steps, 'result': steps[-1]['row'],
            'context': {'party': action.get('party'), 'seed': action.get('seed')}, 'used': False, 'shown': False}]}


def random_world(dice=(2,), levels=(5, 3)):
    world = World('campaign/' + str(uuid.uuid4()))  # le hub n'accepte qu'un uuid
    pcs = [world.characters.add_pc(name=name) for name in ('Lyra', 'Bram')[:len(levels)]]
    for pc, level in zip(pcs, levels):
        world.characters.sheets[pc]['derived']['total_level'] = level
    rules, codex = FakeRules(), []

    def codex_handler(tool, args, token):
        codex.append((tool, dict(args)))
        if tool == 'get_random_table_rules_context':
            found = {'random-table/noms-nordiques': NAMES, 'random-table/rumeurs': EMPTY, 'random-table/grotte': CAVE,
                     'random-table/nuee': NEST,
                     'random-table/nid': {**NEST, 'rows': [{'id': 'deeper', 'label': {'fr': 'Plus bas'}, 'weight': 1,
                                                            'table': NEST['id']}]}}.get(args['table_id'])
            if found is None:
                return ToolResult(False, {'error': {'code': 'not_found'}}, 'not_found')
            linked_tables = [copy.deepcopy(NEST)] if args['table_id'] == 'random-table/nid' else []
            return {'universe_id': args['universe_id'], 'table': copy.deepcopy(found), 'tables': linked_tables}
        if tool == 'list_random_tables':
            return {'items': [{'id': 'random-table/noms-nordiques', 'name': {'fr': 'Noms nordiques'}, 'category': 'name',
                               'rows': NAMES['rows'], 'status': 'corrected'}], 'total': 1}
        return {'items': [], 'total': 0}
    world.registry._backends['codex'] = CallableBackend(codex_handler)
    world.registry._backends['rules'] = CallableBackend(rules)
    # Limites de la table (rpg-hub, `get_table_limits`) : regroupées, sans nom ; `world.limits` modifiable par un test.
    world.limits = {'lines': [], 'veils': []}
    world.registry._backends['hub'] = CallableBackend(
        lambda tool, args, token: world.limits if tool == 'get_table_limits' else ToolResult(False, {}, 'not_found'))
    world.registry._tokens._tokens['rpg-hub'] = 'T'
    world.safety = TableSafety(world.registry, None)
    backend = FakeSceneTable()
    backend.dice = list(dice)
    table, _ = linked(backend)
    memory = SessionMemory(table.engine)
    register_random_table_tools(world.registry, table, memory, world.safety)
    register_scene_tools(world.registry, TableScenes(table))
    ctx = CallContext(view='player', session_id='gm-session', turn_id='turn-1', lang='fr', character_ids=frozenset(pcs),
                      edition_id='dnd5e-srd-5.2.1', campaign_ref=world.campaign_ref, universe_ref='codex:universe/aria')
    return world, rules, codex, backend, memory, ctx


def call(world, name, args, ctx):
    return asyncio.run(world.registry.call('narrator', name, args, ctx))


def gm_lines(memory, view):
    return memory.context('gm-session', view).lines


def test_the_ai_gm_names_an_improvised_npc_from_the_universe_names_table():
    """Acceptation : nom d'un PNJ improvisé tiré dans la table « Noms » de l'univers ; le dé est lancé par la table pour
    le MJ seul (journal), le tirage est noté au journal MJ ; ce qui est gardé est réintégré comme une improvisation."""
    world, rules, codex, backend, memory, ctx = random_world(dice=(2,))
    listed = call(world, 'list_random_tables', {'category': 'name'}, ctx)
    assert listed.ok and listed.data['universe'] == [{'id': 'random-table/noms-nordiques', 'name': 'Noms nordiques',
                                                      'category': 'name', 'rows': 3}]
    drawn = call(world, 'roll_random_table', {'table': 'random-table/noms-nordiques'}, ctx)
    assert drawn.ok and drawn.data['drawn'] and drawn.data['result'] == {'label': 'Sigrun'}
    assert drawn.data['name'] == 'Noms nordiques' and drawn.data['party'] == {'level': 4, 'size': 2}
    # La table et ses renvois viennent du codex en vue MJ, pour la campagne ; rpg-rules tire.
    read = next(args for tool, args in codex if tool == 'get_random_table_rules_context')
    assert read == {'table_id': 'random-table/noms-nordiques', 'universe_id': 'universe/aria', 'campaign_ref': world.campaign_ref}
    sent = rules.requests[-1]['request']['action']
    assert sent['table']['id'] == NAMES['id'] and sent['party'] == {'level': 4, 'size': 2}
    assert rules.requests[-1]['request']['rolls'] == [{'id': 'table_roll:0', 'dice': [2]}]
    # Le dé : lancé par la table, visibilité MJ, avec la table pour raison (journal de la partie).
    [die] = backend.sent('roll')
    assert die['visibility'] == 'gm' and die['expression'] == '1d3'
    assert die['reason'] == 'random-table/noms-nordiques · table_roll:0'
    # Journal MJ du MJ IA : jamais relu pour une narration destinée aux joueurs.
    assert any('Noms nordiques: Sigrun' in line for line in gm_lines(memory, 'gm'))
    assert not any('Sigrun' in line for line in gm_lines(memory, 'player'))
    # Un tirage n'écrit rien dans l'univers ; le PNJ gardé est réintégré comme une improvisation (PS-13).
    assert backend.sent('improvise_element') == []
    npc = call(world, 'improvise_element', {'type': 'npc', 'name': 'Sigrun', 'description': 'Passeuse du fjord.'}, ctx)
    assert npc.ok and backend.sent('improvise_element')[0]['name'] == 'Sigrun'


def test_a_retried_turn_reads_the_same_die_and_a_second_roll_draws_again():
    world, rules, codex, backend, memory, ctx = random_world(dice=(1, 3))
    first = call(world, 'roll_random_table', {'table': 'random-table/noms-nordiques'}, ctx)
    retried = CallContext(**{**ctx.__dict__, 'random_table_rolls': []})  # même tour rejoué après une coupure
    again = call(world, 'roll_random_table', {'table': 'random-table/noms-nordiques'}, retried)
    assert first.data['result'] == again.data['result'] == {'label': 'Hrolf'}
    assert len({args['operation_id'] for args in backend.sent('roll')}) == 1
    second = call(world, 'roll_random_table', {'table': 'random-table/noms-nordiques'}, retried)
    assert second.data['result'] == {'label': 'Eydis'}
    assert len({args['operation_id'] for args in backend.sent('roll')}) == 2


def test_an_empty_table_warns_the_gm_and_draws_nothing():
    world, rules, codex, backend, memory, ctx = random_world()
    result = call(world, 'roll_random_table', {'table': 'random-table/rumeurs'}, ctx)
    assert result.ok and result.data['drawn'] is False and result.data['reason'] == 'table_empty'
    assert backend.sent('roll') == [] and gm_lines(memory, 'gm') == []


def test_a_base_encounter_follows_the_party_level_read_on_the_sheets():
    world, rules, codex, backend, memory, ctx = random_world(dice=(1,), levels=(6, 7))
    drawn = call(world, 'roll_random_table', {'table': 'rules:random_table/encounters-forest'}, ctx)
    assert drawn.data['result'] == {'label': 'Ours-hibou', 'ref': 'monster/owlbear'}  # les loups sont sous le niveau 7
    assert rules.requests[0]['request']['action'] == {'kind': 'roll_table', 'table': 'random_table/encounters-forest',
                                                      'party': {'level': 7, 'size': 2}}
    # Sans fiche lisible, pas de niveau : rpg-rules renvoie au MJ, rien n'est tiré.
    alone = CallContext(**{**ctx.__dict__, 'character_ids': frozenset(), 'random_table_rolls': []})
    refused = call(world, 'roll_random_table', {'table': 'random_table/encounters-forest'}, alone)
    assert refused.data['drawn'] is False and refused.data['reason'] == 'insufficient_context'


def test_random_tables_are_rolled_only_during_the_live_ai_gm_narration():
    world, rules, codex, backend, memory, ctx = random_world()
    consult = CallContext(view='gm', session_id='gm-session', turn_id='turn-1', lang='fr', campaign_ref=world.campaign_ref,
                          universe_ref='codex:universe/aria')
    with pytest.raises(GMError) as refused:
        call(world, 'roll_random_table', {'table': 'random-table/noms-nordiques'}, consult)
    assert refused.value.reason == 'random_table_not_allowed' and backend.sent('roll') == []
    with pytest.raises(GMError):
        call(world, 'roll_random_table', {'table': 'npc/hrolf'}, ctx)
    # Le modèle ne voit jamais les outils du codex ou du moteur qui servent au tirage.
    names = {spec.name for spec in world.registry.specs_for('narrator', 'player')}
    assert {'list_random_tables', 'roll_random_table'} <= names
    assert not names & {'resolve_action', 'get_random_table_rules_context', 'list_universe_random_tables'}


def test_the_scripted_narrator_names_the_npc_from_the_table_and_players_only_get_the_story():
    """Tour scripté (faux fournisseur) : tirage, PNJ réintégré, narration ; la mémoire joueurs n'a que l'histoire."""
    world, rules, codex, backend, memory, ctx = random_world(dice=(3,))
    provider = FakeProvider([calls(('roll_random_table', {'table': 'random-table/noms-nordiques'})),
                             calls(('improvise_element', {'type': 'npc', 'name': 'Eydis', 'description': 'Bûcheronne.'})),
                             'Une bûcheronne, Eydis, sort des fourrés.\nCITE {"npcs": []}'])
    limits = Limits(max_tokens_per_turn=100_000, max_tokens_per_session=1_000_000)
    llm = LLMClient(provider, Settings(provider='fake', limits=limits))
    narrator = Narrator(llm, world.registry, memory)
    req = NarrationRequest('Lyra', 'Nous quittons la route pour la forêt.', 'roleplay', lang='fr')
    narration = asyncio.run(narrator.narrate(req, ctx, SessionBudget(limits).new_turn()))
    narrator.remember(ctx, req, narration)
    assert 'Eydis' in narration.text and narration.visibility == 'all'
    assert 'roll_random_table' in {t.name for t in provider.requests[0].tools}
    assert backend.sent('improvise_element')[0]['name'] == 'Eydis'
    assert [d['visibility'] for d in backend.sent('roll')] == ['gm']
    player = '\n'.join(gm_lines(memory, 'player'))
    assert 'Eydis' in player and 'random table' not in player and 'Noms nordiques' not in player
    with Session(memory.engine) as db:
        rows = db.exec(select(MemoryMessage).where(MemoryMessage.text.contains('random table'))).all()
    assert [row.visibility for row in rows] == ['gm']
    assert '`roll_random_table`' in SYSTEM and '{' not in SYSTEM.split('HORS SCÉNARIO')[1].split('MESSAGES PRIVÉS')[0]


# ---------- Préparation du scénario (TA-7) ----------

def prepared(creature, rules=True):
    from tests.test_preparer import FakeCodex, Tokens, entity, run
    from rpg_gm_agents.db import make_engine
    from rpg_gm_agents.llm.reactive import ReactiveFakeProvider
    from rpg_gm_agents.services import build_services
    codex, fake = FakeCodex(), FakeRules()
    codex.entities['encounter/ambush'] = entity('encounter/ambush', 'Embuscade', 'Des pillards cachés sous le quai.',
                                                scene_id='scene/dock', position=0,
                                                creatures=[{'rules_ref': {'ref': 'rules:' + creature}, 'count': 3}])
    settings = Settings(provider='fake', env='dev', limits=Limits())
    backends = {'codex': codex.backend, **({'rules': CallableBackend(fake)} if rules else {})}
    svc = build_services(settings=settings, llm=LLMClient(ReactiveFakeProvider(), settings), backends=backends,
                         tokens=Tokens(codex), engine=make_engine('sqlite://'))
    return codex, fake, svc, run


def test_the_preparation_fills_a_chest_from_the_treasure_table_of_the_encounter_level():
    """Acceptation : la préparation remplit le butin d'une rencontre depuis la table de trésor adaptée au niveau ; même
    rencontre, même tirage ; le créateur corrige le butin, il n'est plus jamais touché."""
    codex, rules, svc, run = prepared('monster/bandit')  # FP 1/8 : niveau 1
    report = run(svc)
    scene = codex.scene_elements()
    ambush, place = scene[('loot', 'encounter/ambush')], scene[('loot', 'location/dock')]
    potion = {'ref': 'rules:magic_item/potion-of-healing', 'name': {'fr': 'Objet magique inconnu'}, 'quantity': 1,
              'identified': False, 'properties': {'true_name': 'Potion de soins'}}
    assert ambush['data']['items'][-1] == potion and ambush['data']['items'][0]['name'] == {'fr': 'Dague ébréchée'}
    assert place['data']['items'][-1] == potion  # le lieu : niveau des rencontres de la scène
    action = rules.requests[0]['request']['action']
    assert action['table'] == 'random_table/treasure' and action['party'] == {'level': 1} and type(action['seed']) is int
    [treasure] = [r['treasure'] for r in report['results'] if r.get('treasure')]
    assert {t['key'] for t in treasure} == {'encounter/ambush', 'location/dock'} and treasure[0]['level'] == 1
    # La créatrice corrige le butin de la rencontre : la repréparation de la scène ne le touche plus.
    codex.elements[('scene/dock', 'loot', 'encounter/ambush')].update(corrected=True, data={'title': {'fr': 'Rien'}, 'items': []})
    codex.save('scene/dock')
    run(svc)
    assert codex.scene_elements()[('loot', 'encounter/ambush')]['data'] == {'title': {'fr': 'Rien'}, 'items': []}


def test_a_stronger_encounter_draws_in_its_level_band_and_without_rules_the_loot_stays_the_models():
    codex, rules, svc, run = prepared('monster/young-red-dragon')  # FP 10 : niveau 10
    run(svc)
    ambush = codex.scene_elements()[('loot', 'encounter/ambush')]
    assert ambush['data']['items'][-1]['ref'] == 'rules:magic_item/ring-of-protection'
    assert rules.requests[0]['request']['action']['party'] == {'level': 10}
    codex, _, svc, run = prepared('monster/bandit', rules=False)
    report = run(svc)
    assert report['counts'] == {'prepared': 2}
    items = codex.scene_elements()[('loot', 'encounter/ambush')]['data']['items']
    assert not any('ref' in item and item['ref'].startswith('rules:magic_item/') for item in items)


class OfflineTable:
    """Évaluation hors ligne (dev, faux fournisseur) : la table rend le lanceur synchrone du MJ IA."""

    def __init__(self):
        self.rollers = []

    def roller(self, session_id, seed, seq, turn_id, visibility, lang):
        from rpg_gm_agents.dice import DiceRoller
        self.rollers.append(DiceRoller(seed, seq))
        return self.rollers[-1]


def test_offline_evaluation_rolls_with_the_synchronous_dice_and_the_turn_authority_is_checked():
    world, rules, codex, backend, memory, ctx = random_world()
    offline = OfflineTable()
    register_random_table_tools(world.registry, offline, memory, world.safety)
    drawn = call(world, 'roll_random_table', {'table': 'random-table/noms-nordiques'}, ctx)
    assert drawn.ok and drawn.data['drawn'] and drawn.data['result']['label'] in {'Hrolf', 'Sigrun', 'Eydis'}
    # Un tour qui a perdu la main (bail repris) ne lance aucun dé à la table.
    register_random_table_tools(world.registry, table_with_backend(backend), memory, world.safety)
    lost = CallContext(**{**ctx.__dict__, 'random_table_rolls': []})

    async def revoked():
        raise GMError('Turn superseded', reason='turn_superseded')
    lost.authorize = revoked
    with pytest.raises(GMError):
        call(world, 'roll_random_table', {'table': 'random-table/noms-nordiques'}, lost)
    assert backend.sent('roll') == []


def table_with_backend(backend):
    table, _ = linked(backend)
    return table


def test_a_drawn_magic_item_keeps_its_true_name_from_the_players():
    from rpg_gm_agents.random_tables import treasure_item
    item = treasure_item({'label': 'Cape elfique', 'ref': 'magic_item/cloak-of-elvenkind'}, 'fr')
    assert item['identified'] is False and item['ref'] == 'rules:magic_item/cloak-of-elvenkind'
    assert item['name'] == {'fr': 'Objet magique inconnu'} and item['properties'] == {'true_name': 'Cape elfique'}
    assert treasure_item({'label': 'Cloak', 'ref': 'magic_item/cloak-of-elvenkind'}, 'en')['name'] == {'en': 'Unknown magic item'}
    assert treasure_item({'label': 'Un dé en os'}, 'fr') == {'name': {'fr': 'Un dé en os'}, 'quantity': 1}


def test_the_listing_keeps_the_base_tables_when_the_codex_is_down():
    world, rules, codex, backend, memory, ctx = random_world()
    world.registry._backends['codex'] = CallableBackend(
        lambda tool, args, token: ToolResult(False, {'error': {'code': 'upstream_unavailable'}}, 'upstream_unavailable'))
    listed = call(world, 'list_random_tables', {'category': 'loot'}, ctx)
    assert listed.ok and listed.data['universe'] == [] and listed.data['base']


# ---------- Lignes des joueurs (lot 4, TA-9) ----------

def test_a_row_on_a_player_line_is_never_drawn_and_the_lines_go_to_the_rules_engine_without_names():
    """Acceptation : les thèmes sur la ligne d'un joueur (hub) et ceux retirés du scénario (relus pour le tour) vont à
    rpg-rules dans `lines`, qui écarte les lignes marquées avant le tirage ; rien ne revient au modèle sur les limites."""
    world, rules, codex, backend, memory, ctx = random_world(dice=(1,))
    world.limits = {'lines': [{'id': 'spiders-insects', 'label': 'Araignées et insectes'}], 'veils': [{'id': 'gore'}],
                    'free_lines': ['Les noyades']}
    drawn = call(world, 'roll_random_table', {'table': 'random-table/grotte'}, ctx)
    assert drawn.data['drawn'] and drawn.data['result'] == {'label': 'Chauves-souris'}
    action = rules.requests[-1]['request']['action']
    assert action['lines'] == ['spiders-insects']  # ni voile, ni texte libre, ni nom
    assert backend.sent('roll') == []  # une seule ligne restante : aucun dé à lancer
    assert 'spiders' not in json.dumps(drawn.data) and 'Araignées' not in json.dumps(drawn.data)
    # Le tour a déjà relu les limites et le scénario (thèmes retirés par le créateur) : pas de nouvelle lecture.
    turn = CallContext(**{**ctx.__dict__, 'random_table_rolls': [], 'table_lines': ['body-horror', 'spiders-insects']})
    world.limits = RuntimeError('hub down')
    call(world, 'roll_random_table', {'table': 'random-table/grotte'}, turn)
    assert rules.requests[-1]['request']['action']['lines'] == ['body-horror', 'spiders-insects']


def test_a_fully_filtered_table_or_link_warns_the_gm_and_draws_nothing():
    world, rules, codex, backend, memory, ctx = random_world()
    world.limits = {'lines': [{'id': 'body-horror'}]}
    for table in ('random-table/nuee', 'random-table/nid'):  # la table, puis un renvoi vers elle
        result = call(world, 'roll_random_table', {'table': table}, CallContext(**{**ctx.__dict__, 'random_table_rolls': []}))
        assert result.ok and result.data['drawn'] is False and result.data['reason'] == 'table_filtered'
        assert result.data['table'] == NEST['id'] and "players' limits" in result.data['note']
    assert backend.sent('roll') == [] and gm_lines(memory, 'gm') == []


def test_without_the_table_limits_nothing_is_drawn():
    """Limites illisibles (hub en panne, jamais lues) : aucun tirage plutôt qu'une ligne d'un joueur tirée."""
    world, rules, codex, backend, memory, ctx = random_world()
    world.limits = RuntimeError('hub down')
    result = call(world, 'roll_random_table', {'table': 'random-table/grotte'}, ctx)
    assert result.ok and result.data['drawn'] is False and result.data['reason'] == 'limits_unavailable'
    assert rules.requests == [] and backend.sent('roll') == []
    # Sans campagne, pas de joueur donc pas de ligne : le tirage part sans `lines`.
    alone = CallContext(**{**ctx.__dict__, 'campaign_ref': None, 'random_table_rolls': []})
    assert call(world, 'roll_random_table', {'table': 'rules:random_table/encounters-forest'}, alone).data['drawn']
    assert 'lines' not in rules.requests[-1]['request']['action']


def test_the_preparation_draws_the_treasure_without_the_themes_removed_from_the_scenario():
    """Préparation (avant toute table, donc sans ligne de joueur) : les thèmes que le créateur a retirés du scénario."""
    codex, rules, svc, run = prepared('monster/bandit')
    codex.entities['scenario/light']['data']['sensitive_themes'] = [
        {'theme': 'gore', 'treatment': 'removed'}, {'theme': 'torture', 'treatment': 'veil'}]
    run(svc)
    assert rules.requests and rules.requests[0]['request']['action']['lines'] == ['gore']
