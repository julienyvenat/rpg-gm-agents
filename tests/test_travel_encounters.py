"""Carte du monde, lot 3 (CDC « Carte du monde et voyages », MO-10, MO-11) : le MJ IA tire une table de rencontres pour
une étape du voyage ; une rencontre tirée arrête le voyage sur la carte (outil MCP `halt_travel` de rpg-table) et le
résultat ne revient qu'à lui. Il reprend ensuite le voyage et pose les rencontres prévues par son scénario sur un
tronçon."""
import json
import uuid

import pytest

from rpg_gm_agents.errors import GMError
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.mcp_clients.registry import CallContext
from rpg_gm_agents.table_dice import register_rules_tools
from tests.test_hidden_rolls import TABLE
from tests.test_random_tables import call, gm_lines, random_world

ROUTE = 'route/' + str(uuid.uuid4())
ROADS = {'id': 'codex:random-table/routes-du-royaume', 'name': {'fr': 'Routes du royaume'}, 'category': 'encounter',
         'rows': [{'id': 'brigands', 'label': {'fr': 'Brigands au gué des Saules'}, 'ref': 'monster/bandit', 'weight': 1},
                  {'id': 'loups', 'label': {'fr': 'Loups affamés'}, 'ref': 'monster/wolf', 'weight': 1}]}


def journey(status='validated'):
    """rpg-table double : le voyage de la campagne (vue MJ) et les commandes du lot 3, enregistrées."""
    world, rules, codex, backend, memory, ctx = random_world(dice=(1,))
    state = {'status': status, 'day': 1, 'at': 0.0, 'encounter': None, 'planned': []}
    parent = backend.call

    def view():
        route = {'id': ROUTE, 'status': state['status'], 'day': state['day'], 'days': 3, 'distance_miles': 72,
                 'at': state['at'], 'planned': state['planned']}
        return {'map_id': 'map/monde', 'position': [0.3, 0.4], 'route': route | ({'encounter': state['encounter']}
                                                                                 if state['encounter'] else {})}

    async def travel_call(tool, arguments, *, token, request_id):
        if tool not in ('get_travel', 'halt_travel', 'resume_travel', 'plan_travel_encounter', 'advance_travel'):
            return await parent(tool, arguments, token=token, request_id=request_id)
        backend.calls.append((tool, dict(arguments)))
        assert arguments['session_id'] == TABLE
        if tool == 'halt_travel':
            state.update(status='halted', at=arguments['at'], encounter={'source': 'gm', 'label': arguments.get('label'),
                                                                        'day': 2, 'at': arguments['at']})
        elif tool == 'advance_travel':
            due = [p for p in state['planned'] if p['day'] == state['day'] + 1 and p['at'] > state['at']]
            if due:  # comme rpg-table : la journée s'arrête sur la rencontre prévue
                state['planned'].remove(due[0])
                state.update(status='halted', at=due[0]['at'], encounter={'source': 'scenario', 'label': due[0]['label']})
            else:
                state.update(day=state['day'] + 1, at=0.0)
        elif tool == 'resume_travel':
            state['status'] = 'validated'
        elif tool == 'plan_travel_encounter':
            state['planned'].append({k: arguments[k] for k in ('day', 'at', 'label')})
        return ToolResult(True, view())
    backend.call = travel_call
    register_rules_tools(world.registry, backend.table)
    universe = dict(ROADS)

    def codex_handler(tool, args, token, previous=world.registry._backends['codex'].handler):
        if tool == 'get_random_table_rules_context' and args['table_id'] == 'random-table/routes-du-royaume':
            return {'universe_id': args['universe_id'], 'table': universe, 'tables': []}
        return previous(tool, args, token)
    world.registry._backends['codex'].handler = codex_handler
    return world, backend, memory, ctx


@pytest.fixture(autouse=True)
def bound_table(monkeypatch):
    """`random_world` lie la table de la partie ; on garde l'objet `TableDice` pour les outils du voyage."""
    from tests import test_random_tables
    original = test_random_tables.linked

    def linked(backend):
        table, link = original(backend)
        backend.table = table
        return table, link
    monkeypatch.setattr(test_random_tables, 'linked', linked)


def test_an_encounter_drawn_on_the_road_stops_the_journey_and_stays_with_the_gm():
    """Acceptation : à l'étape du 2e jour, la table « routes du royaume » tire une rencontre ; le voyage s'arrête sur la
    carte (midi par défaut) avec la rencontre gardée au MJ ; rien n'est dit aux joueurs."""
    world, backend, memory, ctx = journey()
    out = call(world, 'roll_travel_encounter', {'table': 'random-table/routes-du-royaume'}, ctx)
    assert out.ok and out.data['drawn'] is True
    assert out.data['result'] == {'label': 'Brigands au gué des Saules', 'ref': 'monster/bandit'}
    [halt] = backend.sent('halt_travel')
    assert halt['route_id'] == ROUTE and halt['at'] == 0.5 and halt['label'] == 'Brigands au gué des Saules'
    assert halt['ref'] == 'monster/bandit' and 'reason' not in halt  # la phrase aux joueurs, le MJ IA la dira en jouant
    assert out.data['journey']['status'] == 'halted' and out.data['journey']['halted'] is True
    [roll] = backend.sent('roll')
    assert roll['visibility'] == 'gm'  # le dé du tirage est un jet du MJ
    assert any('Brigands' in line for line in gm_lines(memory, 'gm'))
    assert not any('Brigands' in line for line in gm_lines(memory, 'player'))
    # Voyage arrêté : pas de deuxième tirage tant que le MJ IA ne l'a pas repris.
    again = call(world, 'roll_travel_encounter', {'table': 'random-table/routes-du-royaume'},
                 CallContext(**{**ctx.__dict__, 'random_table_rolls': []}))
    assert again.data['reason'] == 'journey_halted' and again.data['journey']['status'] == 'halted' and len(backend.sent('halt_travel')) == 1 and len(backend.sent('roll')) == 1


def test_no_journey_no_draw_and_resume_then_planned_encounter():
    world, backend, memory, ctx = journey(status='arrived')
    idle = call(world, 'roll_travel_encounter', {'table': 'random-table/routes-du-royaume'}, ctx)
    assert idle.data['drawn'] is False and idle.data['reason'] == 'no_journey' and backend.sent('roll') == []

    world, backend, memory, ctx = journey()
    halted = call(world, 'halt_travel', {'at': 0.25, 'label': 'Loups', 'reason': 'Des hurlements au loin.'}, ctx)
    assert halted.data['status'] == 'halted' and halted.data['encounter']['label'] == 'Loups'
    [halt] = backend.sent('halt_travel')
    assert halt['reason'] == 'Des hurlements au loin.' and halt['lang'] == 'fr'
    resumed = call(world, 'resume_travel', {}, ctx)
    assert resumed.data['status'] == 'validated' and resumed.data['resumed'] is True
    assert call(world, 'resume_travel', {}, ctx).data == {'resumed': False, 'reason': 'not_halted'}
    planned = call(world, 'plan_travel_encounter', {'day': 3, 'at': 0.5, 'label': 'Le pont gardé',
                                                    'ref': 'codex:encounter/pont-garde'}, ctx)
    [plan] = backend.sent('plan_travel_encounter')
    assert plan == {'session_id': TABLE, 'operation_id': plan['operation_id'], 'route_id': ROUTE, 'day': 3, 'at': 0.5,
                    'label': 'Le pont gardé', 'ref': 'codex:encounter/pont-garde'}
    assert planned.data['planned'] == [{'day': 3, 'at': 0.5, 'label': 'Le pont gardé'}]
    call(world, 'plan_travel_encounter', {'day': 3, 'at': 0.5, 'label': 'Le pont gardé', 'ref': 'codex:encounter/pont-garde'}, ctx)
    assert len({p['operation_id'] for p in backend.sent('plan_travel_encounter')}) == 1  # rejoué : même opération


def test_the_human_gm_consultation_cannot_stop_the_journey():
    world, backend, memory, ctx = journey()
    consult = CallContext(**{**ctx.__dict__, 'view': 'gm'})
    for name, args in (('halt_travel', {'at': 0.5}), ('resume_travel', {}), ('plan_travel_encounter', {'day': 2, 'at': 0.5, 'label': 'x'}),
                       ('roll_travel_encounter', {'table': 'random-table/routes-du-royaume'})):
        with pytest.raises(GMError):
            call(world, name, args, consult)
    assert backend.sent('halt_travel') == [] and 'Brigands' not in json.dumps(backend.calls)


def test_after_a_planned_encounter_and_resume_the_next_day_call_finishes_the_day():
    """Une rencontre prévue arrête la journée ; après la reprise, `advance_travel` est une autre opération (sinon la table
    rejouerait l'arrêt et le voyage resterait bloqué)."""
    world, backend, memory, ctx = journey()
    call(world, 'plan_travel_encounter', {'day': 2, 'at': 0.5, 'label': 'Embuscade'}, ctx)
    stopped = call(world, 'advance_travel', {}, ctx)
    assert stopped.data['status'] == 'halted' and stopped.data['encounter']['label'] == 'Embuscade'
    call(world, 'resume_travel', {}, ctx)
    finished = call(world, 'advance_travel', {}, ctx)
    assert finished.data['status'] == 'validated' and finished.data['day'] == 2
    first, second = [a['operation_id'] for a in backend.sent('advance_travel')]
    assert first != second
    # Un arrêt demandé sur un voyage déjà arrêté (tour relancé) rend l'état en cours sans nouvelle commande.
    call(world, 'halt_travel', {'at': 0.25}, ctx)
    again = call(world, 'halt_travel', {'at': 0.25}, ctx)
    assert again.data['halted'] is True and len(backend.sent('halt_travel')) == 1
