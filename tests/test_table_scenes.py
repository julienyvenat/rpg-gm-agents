"""Préparation du scénario, lot 5 (CDC v1.0, §13) : le MJ IA déclenche le contenu préparé, ajoute en direct, signale le
hors scénario et, une fois le délai réglé par l'hôte écoulé, ramène les joueurs au scénario (faux fournisseur réactif)."""
import asyncio
import copy

import pytest

from rpg_gm_agents.agents.narrator import NarrationRequest, SYSTEM, facts_for
from rpg_gm_agents.errors import GMError
from rpg_gm_agents.llm.reactive import ReactiveFakeProvider
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext
from rpg_gm_agents.table_scenes import TableScenes, register_scene_tools, scenario_facts
from rpg_gm_agents.testing.hidden_table import TABLE, FakeHiddenTable
from rpg_gm_agents.testing.world import World
from tests.test_hidden_rolls import linked, narrations, play, services_with

CATALOG = {'scenario_id': 'scenario/light', 'current': {'scene_id': 'scene/dock', 'title': 'Le quai'},
           'scenes': [{'id': 'scene/dock', 'title': 'Le quai', 'state': 'ready'}, {'id': 'scene/cliff', 'title': 'La falaise', 'state': 'ready'}],
           'off_script': {'active': False, 'since': None, 'minutes': 0, 'return_delay_minutes': 15, 'due': False}}


class FakeSceneTable(FakeHiddenTable):
    """Outils « scènes préparées » de rpg-table, en plus des jets cachés : reçus idempotents, hors scénario réglable."""

    def __init__(self):
        super().__init__()
        self.catalog = copy.deepcopy(CATALOG)
        self.scene_receipts = {}

    def off(self, minutes, delay=15):
        self.catalog['off_script'] = {'active': True, 'since': 1.0, 'minutes': minutes, 'return_delay_minutes': delay,
                                      'due': minutes >= delay}

    async def call(self, tool, arguments, *, token, request_id):
        if tool not in ('get_prepared_scenes', 'get_prepared_scene', 'launch_prepared_scene', 'play_prepared_element',
                        'add_live_content', 'improvise_element', 'set_off_script'):
            return await super().call(tool, arguments, token=token, request_id=request_id)
        self.calls.append((tool, dict(arguments)))
        assert arguments['session_id'] == TABLE
        if tool == 'get_prepared_scenes':
            return ToolResult(True, copy.deepcopy(self.catalog))
        if tool == 'get_prepared_scene':
            return ToolResult(True, {'scene_id': arguments['scene_id'], 'title': 'Le quai', 'waiting_texts': 2, 'elements': [
                {'id': 'prepared/dock-line', 'kind': 'npc_line', 'npc_id': 'npc/mara', 'text': 'Restez près de moi.',
                 'media': 1, 'played': False, 'improvised': False}]})
        if arguments['operation_id'] in self.scene_receipts:
            return ToolResult(True, self.scene_receipts[arguments['operation_id']])
        receipt = {'operation_id': arguments['operation_id']}
        if tool == 'launch_prepared_scene':
            self.catalog['current'] = {'scene_id': arguments['scene_id'], 'title': arguments['scene_id']}
            receipt['scene_id'] = arguments['scene_id']
        elif tool == 'set_off_script':
            if arguments['off_script']:
                self.off(0)
            else:
                self.catalog['off_script'] = copy.deepcopy(CATALOG['off_script'])
            receipt['off_script'] = self.catalog['off_script']
        elif tool == 'improvise_element':
            receipt['resource_id'] = arguments['type'] + '/le-passeur-abc123'
        elif tool == 'add_live_content':
            receipt['reintegrated'] = 'prepared/dock-npc_line-live'
        self.scene_receipts[arguments['operation_id']] = receipt
        return ToolResult(True, receipt)

    def sent(self, tool):
        return [args for name, args in self.calls if name == tool]


@pytest.fixture
def scene_world():
    world = World()
    backend = FakeSceneTable()
    table, tokens = linked(backend)
    register_scene_tools(world.registry, TableScenes(table))
    ctx = CallContext(view='player', session_id='gm-session', turn_id='turn-1', lang='fr', character_ids=frozenset(),
                      edition_id='dnd5e-srd-5.2.1', campaign_ref=world.campaign_ref)
    return world, backend, tokens, ctx


def call(world, name, args, ctx):
    return asyncio.run(world.registry.call('narrator', name, args, ctx))


def test_the_ai_gm_reads_and_triggers_prepared_content_without_regenerating_it(scene_world):
    world, backend, tokens, ctx = scene_world
    listed = call(world, 'list_prepared_content', {}, ctx)
    assert listed.ok and listed.data['content']['elements'][0]['id'] == 'prepared/dock-line'
    assert ('rpg-table', ('table:read',), 'gm') in tokens.requests
    played = call(world, 'play_prepared_content', {'element_id': 'prepared/dock-line'}, ctx)
    assert played.ok and played.data['applied']
    sent = backend.sent('play_prepared_element')
    assert sent[0]['element_id'] == 'prepared/dock-line' and sent[0]['lang'] == 'fr'
    assert ('rpg-table', ('table:state', 'table:write'), 'gm') in tokens.requests
    # Même tour, même demande : même opération, rien n'est diffusé deux fois.
    call(world, 'play_prepared_content', {'element_id': 'prepared/dock-line'}, ctx)
    assert len({args['operation_id'] for args in backend.sent('play_prepared_element')}) == 1
    assert call(world, 'launch_prepared_scene', {'scene_id': 'scene/cliff'}, ctx).data['scene_id'] == 'scene/cliff'
    live = call(world, 'add_live_content', {'kind': 'npc_line', 'npc_id': 'npc/mara', 'text': 'Pas un pas de plus.'}, ctx)
    assert live.data['reintegrated'] == 'prepared/dock-npc_line-live'
    npc = call(world, 'improvise_element', {'type': 'npc', 'name': 'Le Passeur', 'description': 'Un vieil homme.'}, ctx)
    assert npc.data['resource_id'] == 'npc/le-passeur-abc123'
    with pytest.raises(GMError):
        call(world, 'launch_prepared_scene', {'scene_id': 'scène'}, ctx)


def test_a_human_gm_consultation_never_plays_anything_at_the_table(scene_world):
    world, backend, _, ctx = scene_world
    gm = CallContext(view='gm', session_id='gm-session', turn_id='turn-1', lang='fr', campaign_ref=world.campaign_ref)
    for name, args in (('flag_off_scenario', {}), ('play_prepared_content', {'element_id': 'prepared/dock-line'})):
        try:
            result = call(world, name, args, gm)
            assert not result.ok
        except GMError as error:
            assert error.reason == 'prepared_content_not_allowed'
    assert not backend.sent('set_off_script') and not backend.sent('play_prepared_element')


def test_the_return_is_due_only_after_the_delay_set_by_the_host():
    assert scenario_facts({'scenario_id': None}) is None
    facts = scenario_facts(CATALOG)
    assert facts['current_scene'] == {'id': 'scene/dock', 'title': 'Le quai'} and 'return_to_scenario' not in facts
    late = copy.deepcopy(CATALOG)
    late['off_script'] = {'active': True, 'minutes': 16.0, 'return_delay_minutes': 15, 'due': True}
    due = scenario_facts(late)['return_to_scenario']
    assert due == {'due': True, 'scene_id': 'scene/dock', 'title': 'Le quai'}
    shown = facts_for(NarrationRequest('Lyra', 'Je suis le passeur.', 'roleplay', lang='fr', scenario=scenario_facts(late)))
    assert shown['return_to_scenario']['scene_id'] == 'scene/dock' and 'return_to_scenario' not in shown['scenario']
    assert '`return_to_scenario`' in SYSTEM and '`flag_off_scenario`' in SYSTEM


def test_the_reactive_fake_ai_gm_brings_the_players_back_after_the_delay():
    """§13 : scénario scripté avec le faux fournisseur réactif ; avant le délai il improvise, après il ramène."""
    world = World()
    pcs = [world.characters.add_pc(name='Lyra')]
    backend = FakeSceneTable()
    backend.off(5)  # sortis du scénario depuis 5 minutes, délai de 15
    svc = services_with([], backend, world, provider=ReactiveFakeProvider())
    before_delay = {}

    def delay_elapsed():
        before_delay.update(off=len(backend.sent('set_off_script')), launch=len(backend.sent('launch_prepared_scene')))
        backend.off(16)  # le délai réglé par l'hôte est écoulé
    transcript = play(svc, pcs, ['Lyra'], [{'text': 'Je suis le passeur vers la crique.', 'actor': 0},
                                           {'text': 'Je continue à explorer la crique.', 'actor': 0, 'before': delay_elapsed}])
    early, late = narrations(transcript)
    assert before_delay == {'off': 0, 'launch': 0} and 'ramène' not in early
    assert 'ramène Lyra' in late and 'Le quai' in late
    assert backend.sent('set_off_script')[0]['off_script'] is False
    assert backend.sent('launch_prepared_scene') == []  # retour à la scène en cours : sa narration n'est pas rejouée
    assert backend.catalog['off_script']['active'] is False


def test_returning_to_another_scene_launches_it(scene_world):
    world, backend, _, ctx = scene_world
    backend.off(20)
    result = call(world, 'return_to_scenario', {'scene_id': 'scene/cliff'}, ctx)
    assert result.data['scene']['scene_id'] == 'scene/cliff'
    assert backend.sent('launch_prepared_scene')[0]['scene_id'] == 'scene/cliff'
    again = call(world, 'return_to_scenario', {'scene_id': 'scene/cliff'}, ctx)  # même tour : rien de rejoué
    assert again.data['scene']['reason'] == 'already_current' or len({a['operation_id'] for a in backend.sent('launch_prepared_scene')}) == 1
