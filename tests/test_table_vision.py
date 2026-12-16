"""Vision per character for the AI GM, doors and lights (CDC Murs, portes, vision et éclairage, lot 8, MV-29).

The AI GM knows the whole map but narrates only what the characters perceive: the table gives the vision of each
character (`get_party_vision`); the narrator reads it in its scene context, the narration review asks whether an
unperceived creature is shown as seen; doors, lights and ambiance go through the table like for the human GM."""
import asyncio

import pytest

from rpg_gm_agents.errors import GMError
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext, ToolRegistry
from rpg_gm_agents.table_combat import scene_facts, vision_facts
from rpg_gm_agents.table_dice import register_rules_tools
from rpg_gm_agents.turn_review import QUESTION, Citations, Known, Problem, TurnReviewer, stage1, stage2_messages
from tests.test_table_mode import TABLE, linked
from tests.test_table_rules import RulesTable, player

HERO = 'token/8c0e7e1e-2f6c-4a8e-9a43-9d8f5d1c0003'
VISION = {'walls': True, 'ambiance': 'night', 'characters': [
    {'token_id': HERO, 'character_ref': 'characters:character/lyra', 'name': {'fr': 'Lyra'}, 'light': 'dim',
     'creatures': [{'token_id': 'token/g', 'name': {'fr': 'Gobelin'}, 'perception': 'seen', 'x': 2, 'y': 3},
                   {'token_id': 'token/s', 'name': {'fr': 'Ombre rôdeuse'}, 'perception': 'spotted', 'x': 6, 'y': 3}],
     'doors': [{'id': 'gate', 'c': [.5, .4, .5, .6], 'door': 'closed'}]}],
    'creatures': [{'token_id': 'token/g', 'source_ref': 'codex:npc/gobelin', 'name': {'fr': 'Gobelin'}, 'perceived': 'seen'},
                  {'token_id': 'token/s', 'source_ref': 'codex:npc/ombre', 'name': {'fr': 'Ombre rôdeuse'}, 'perceived': 'spotted'},
                  {'token_id': 'token/o', 'source_ref': 'codex:npc/orc-chef', 'name': {'fr': 'Chef orque'}, 'perceived': None}]}


def test_the_narrator_learns_what_each_character_perceives():
    facts = vision_facts(VISION, 'fr')
    assert 'Lyra (light dim) sees Gobelin' in facts and 'makes out 1 unclear shape(s) (never name them)' in facts
    assert 'knows 1 door(s) (closed)' in facts and '1 creature(s) on the map are perceived by no character' in facts
    assert 'Chef orque' not in facts and 'Ombre rôdeuse' not in facts  # unseen or a silhouette: never named
    unknown = {**VISION, 'characters': [{**VISION['characters'][0], 'creatures': [
        {'token_id': 'token/l', 'name': {'fr': 'Liche'}, 'perception': 'seen', 'identified': False}]}]}
    assert 'Liche' not in vision_facts(unknown, 'fr') and 'makes out 1 unclear shape' in vision_facts(unknown, 'fr')
    assert vision_facts({'walls': False, 'characters': []}) == '' and vision_facts(None) == '' and vision_facts({'walls': True}) == ''


def test_the_scene_facts_name_only_the_creatures_a_character_sees_clearly():
    """Recette du lot 9 (YVE-199) : la liste des pions de la scène nommait aussi les créatures que personne ne perçoit."""
    def npc(ident, name, **extra):
        return {'id': ident, 'source_ref': 'codex:npc/' + ident.split('/')[1], 'name': {'fr': name},
                'visibility': 'public', **extra}
    poisoned = {'rules': {'conditions': [{'id': 'condition/poisoned'}]}}
    snapshot = {'tokens': [npc('token/g', 'Gobelin'), npc('token/s', 'Ombre rôdeuse'), npc('token/o', 'Chef orque', **poisoned)]}
    facts = scene_facts(snapshot, 'fr', VISION)
    assert 'NPC/monster tokens on the map: Gobelin.' in facts, facts
    assert 'Chef orque' not in facts and 'Ombre rôdeuse' not in facts  # unseen, or only a silhouette
    unknown = {**VISION, 'creatures': [{**c, 'identified': False} if c['token_id'] == 'token/g' else c
                                       for c in VISION['creatures']]}
    assert 'Gobelin' not in scene_facts(snapshot, 'fr', unknown)  # seen but not identified: an unknown shape
    # Without walls (or without a vision), every public token is named, as before.
    for vision in (None, {'walls': False, 'characters': []}):
        assert 'Chef orque; Gobelin; Ombre rôdeuse' in scene_facts(snapshot, 'fr', vision)
    # Nobody sees anyone clearly: counted, never named, and a combat can still start (an ambush, a shape attacked).
    dark = {**VISION, 'creatures': [{**c, 'perceived': None if c['token_id'] == 'token/g' else c['perceived']}
                                    for c in VISION['creatures']]}
    facts = scene_facts(snapshot, 'fr', dark)
    assert '3 creature(s) no character sees clearly' in facts and 'never declare starts_combat' not in facts, facts
    assert all(name not in facts for name in ('Gobelin', 'Chef orque', 'Ombre rôdeuse')), facts
    # A map with walls whose vision cannot be read, or whose computation failed at the table: nothing is named (fail
    # closed), the creatures are only counted.
    for table_vision in ({'walls': 4, 'status': 'ok'}, {'walls': None, 'status': 'failed'}):
        facts = scene_facts({**snapshot, 'vision': table_vision}, 'fr', None)
        assert all(name not in facts for name in ('Gobelin', 'Chef orque', 'Ombre rôdeuse')), facts
        assert '3 creature(s) no character sees clearly' in facts, facts


def test_the_review_asks_whether_an_unperceived_creature_is_shown_as_seen():
    known = Known()

    async def read():
        return VISION
    reviewer = TurnReviewer(engine=None, registry=None, llm=None)
    asyncio.run(reviewer._from_vision('s', 'fr', known, read))
    assert known.unseen == {'npc/ombre', 'npc/orc-chef'} and 'vision' in known.sources
    assert known.names['npc/orc-chef'] == 'Chef orque'
    verdict = stage1('Le Chef orque lève sa hache derrière la porte.', None, known, {})
    assert verdict.verdict == 'unsure' and [(p.code, p.ref) for p in verdict.unsure] == [('npc_unseen', 'npc/orc-chef')]
    cited = stage1('Une silhouette bouge.', Citations(npcs=['npc/ombre']), known, {})
    assert [(p.code, p.ref) for p in cited.unsure] == [('npc_unseen', 'npc/ombre')]
    assert stage1('Le Gobelin recule.', Citations(npcs=['npc/gobelin']), known, {}).verdict == 'pass'
    question = stage2_messages('x', [Problem('npc_unseen', 'npc/orc-chef', 'Chef orque')])[1].content
    assert 'no character can see Chef orque clearly' in question and 'Hearing a sound' in QUESTION['npc_unseen']
    assert 'clearly' in Problem('npc_unseen', 'npc/orc-chef', 'Chef orque').reason()


def test_a_seen_but_unidentified_creature_counts_as_unseen_for_the_review():
    known = Known()
    vision = {'walls': True, 'characters': [], 'creatures': [
        {'token_id': 'token/l', 'source_ref': 'codex:npc/liche', 'name': {'fr': 'Liche'}, 'perceived': 'seen', 'identified': False}]}

    async def read():
        return vision
    asyncio.run(TurnReviewer(engine=None, registry=None, llm=None)._from_vision('s', 'fr', known, read))
    assert known.unseen == {'npc/liche'}


def test_without_walls_or_vision_nothing_is_checked():
    for vision in ({'walls': False, 'characters': []}, None, {'error': 'x'}):
        known = Known()

        async def read(value=vision):
            return value
        asyncio.run(TurnReviewer(engine=None, registry=None, llm=None)._from_vision('s', 'fr', known, read))
        assert known.unseen == set() and 'vision' not in known.sources


class VisionTable(RulesTable):
    """Table double for the vision tools: the party's vision, versioned door, light and ambiance commands."""

    async def call(self, tool, arguments, *, token, request_id):
        if tool not in ('get_party_vision', 'update_door', 'use_door', 'toggle_light', 'set_ambiance', 'set_token_altitude'):
            return await super().call(tool, arguments, token=token, request_id=request_id)
        self.calls.append((tool, dict(arguments)))
        assert arguments['session_id'] == TABLE
        if tool == 'get_party_vision':
            return ToolResult(True, VISION)
        if arguments['operation_id'] in self.receipts:
            return ToolResult(True, self.receipts[arguments['operation_id']])
        if arguments['expected_version'] != self.version:
            return ToolResult(False, {'error': {'code': 'conflict'}}, 'conflict')
        if tool == 'use_door' and arguments.get('method') is None:
            return ToolResult(False, {'error': {'code': 'door_locked'}}, 'door_locked')
        self.version += 1
        receipt = {'operation_id': arguments['operation_id'], 'version': self.version} | (
            {'door': 'open', 'success': True, 'roll': {'dice': [17], 'total': 20}} if tool == 'use_door' else {})
        self.receipts[arguments['operation_id']] = receipt
        return ToolResult(True, receipt)


def setup():
    backend = VisionTable()
    table, tokens = linked(backend)
    registry = ToolRegistry({}, tokens)
    register_rules_tools(registry, table)
    return backend, registry


def call(registry, name, args, ctx=None):
    return asyncio.run(registry.call('narrator', name, args, ctx or player()))


def test_the_ai_gm_reads_the_vision_and_handles_doors_lights_and_ambiance_through_the_table():
    backend, registry = setup()
    vision = call(registry, 'party_vision', {})
    assert vision.ok and vision.data['characters'][0]['light'] == 'dim'
    door = call(registry, 'update_door', {'wall_id': 'gate', 'door': 'locked'})
    assert door.ok, door
    sent = [args for tool, args in backend.calls if tool == 'update_door'][0]
    assert {k: sent[k] for k in ('wall_id', 'door', 'expected_version')} == {'wall_id': 'gate', 'door': 'locked', 'expected_version': 5}
    again = call(registry, 'update_door', {'wall_id': 'gate', 'door': 'locked'})  # a retried turn acts once
    assert again.data == door.data and backend.version == 6
    with pytest.raises(GMError) as locked:  # the table's refusal keeps its code: try pick or force
        call(registry, 'use_door', {'wall_id': 'gate', 'token_id': HERO})
    assert locked.value.reason == 'door_locked'
    picked = call(registry, 'use_door', {'wall_id': 'gate', 'token_id': HERO, 'method': 'pick'})
    assert picked.ok and picked.data['door'] == 'open'
    assert [args for tool, args in backend.calls if tool == 'use_door'][-1]['token_id'] == HERO.removeprefix('token/')
    assert call(registry, 'toggle_light', {'light_id': 'brazier', 'on': False}).ok
    assert call(registry, 'set_ambiance', {'ambiance': 'night'}).ok
    assert [args['ambiance'] for tool, args in backend.calls if tool == 'set_ambiance'] == ['night']
    # Hauteur et altitude, lot 1 (HA-4): the AI GM sets the altitude of a winged enemy, the table takes the bare UUID.
    assert call(registry, 'set_token_altitude', {'token_id': HERO, 'altitude_m': 9}).ok
    assert [(a['token_id'], a['altitude_m']) for t, a in backend.calls if t == 'set_token_altitude'] == [
        (HERO.removeprefix('token/'), 9)]


def test_in_a_human_gm_consultation_the_ai_only_reads():
    backend, registry = setup()
    gm = CallContext(view='gm', session_id='gm-session', turn_id='turn-1', lang='fr')
    assert call(registry, 'party_vision', {}, gm).ok
    for name, args in (('update_door', {'wall_id': 'gate', 'door': 'open'}), ('toggle_light', {'light_id': 'b', 'on': True}),
                       ('set_ambiance', {'ambiance': 'day'}), ('use_door', {'wall_id': 'gate', 'token_id': HERO}),
                       ('set_token_altitude', {'token_id': HERO, 'altitude_m': 3})):
        with pytest.raises(GMError) as refused:
            call(registry, name, args, gm)
        assert refused.value.reason == 'vision_change_not_allowed', name
    assert not [tool for tool, _ in backend.calls if tool != 'get_party_vision']
