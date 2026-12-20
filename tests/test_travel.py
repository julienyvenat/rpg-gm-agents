"""Voyages avec le MJ IA (CDC Carte du monde et voyages, lot 2, MO-7) : la table envoie un tour `travel_route`, le MJ IA
valide ou refuse l'itinéraire du joueur par l'outil MCP `decide_route` ; il trace aussi un itinéraire et fait avancer le
voyage jour par jour."""
import asyncio
import uuid

import pytest
from pydantic import ValidationError

from rpg_gm_agents.api.routes import TurnBody
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.testing.world import World
from tests.test_hidden_rolls import TABLE, play, services_with

ROUTE = 'route/' + str(uuid.uuid4())
TEXT = ("Un joueur propose un itinéraire de 72 miles au rythme normal, environ 3 jour(s). Validez-le avec decide_route s'il "
        "convient à l'histoire, sinon refusez en expliquant pourquoi.")


class TravelTable:
    """Table double : enregistre chaque appel MCP, répond aux outils du voyage comme rpg-table."""

    def __init__(self, status='proposed'):
        self.calls, self.status, self.day = [], status, 0

    def view(self):
        return {'map_id': 'map/monde', 'position': [0.1, 0.4], 'trail': [[0.1, 0.4]], 'scales': {}, 'revision': 2,
                'route': {'id': ROUTE, 'status': self.status, 'by': 'player', 'pace': 'normal', 'terrain': None, 'road': False,
                          'mounted': False, 'distance_miles': 72, 'days': 3, 'day': self.day, 'points': [[0.1, 0.4], [0.5, 0.4]],
                          'estimate': {'days': 3}, 'referral': None}}

    async def call(self, tool, arguments, *, token, request_id):
        self.calls.append((tool, dict(arguments)))
        assert arguments['session_id'] == TABLE
        if tool == 'get_travel':
            return ToolResult(True, self.view())
        if tool == 'decide_route':
            self.status = {'validate': 'validated', 'refuse': 'refused', 'stop': 'stopped'}[arguments['decision']]
            return ToolResult(True, self.view())
        if tool == 'propose_route':
            self.status = 'proposed'
            return ToolResult(True, self.view())
        if tool == 'advance_travel':
            self.day += 1
            self.status = 'arrived' if self.day == 3 else 'validated'
            return ToolResult(True, self.view() | {'clock': {'seconds': self.day * 86400, 'visible': True}})
        return ToolResult(True, {'items': [], 'version': 3})


def sent(backend, tool):
    return [args for name, args in backend.calls if name == tool]


def turn():
    return [{"text": TEXT, "actor": 0, "trigger": "travel_route", "route_id": ROUTE}]


def test_ai_gm_validates_a_route_that_suits_the_story():
    world = World()
    pcs = [world.characters.add_pc(name="Lyra")]
    backend = TravelTable()
    verdict = {"accept": True, "reason": "Port-Brume vous attend : en route !"}
    svc = services_with([verdict], backend, world)
    [played] = play(svc, pcs, ["Lyra"], turn())
    [decision] = sent(backend, 'decide_route')
    assert decision['route_id'] == ROUTE and decision['decision'] == 'validate' and decision['reason'] == verdict['reason']
    names = [e["event"] for e in played["events"]]
    assert "intent" not in names and "narration" not in names and names[-1] == "turn.completed"
    [event] = [e for e in played["events"] if e["event"] == "travel_route.decided"]
    assert event["visibility"] == "gm" and event["data"]["accepted"] is True
    # Le modèle a lu la demande et l'itinéraire, jamais ses coordonnées.
    [request] = svc.llm.provider.requests
    prompt = request.messages[-1].content
    assert "72 miles" in prompt and '"distance_miles": 72' in prompt and "points" not in prompt


def test_ai_gm_refuses_and_explains_why_and_never_without_a_reason():
    world = World()
    pcs = [world.characters.add_pc(name="Lyra")]
    backend = TravelTable()
    verdict = {"accept": False, "reason": "Le pont est tombé hier : aucun chemin ne passe par là."}
    svc = services_with([verdict], backend, world)
    play(svc, pcs, ["Lyra"], turn())
    [decision] = sent(backend, 'decide_route')
    assert decision['decision'] == 'refuse' and decision['reason'] == verdict['reason']
    silent = TravelTable()
    svc = services_with([{"accept": False, "reason": " "}], silent, world)
    [played] = play(svc, pcs, ["Lyra"], turn())
    assert sent(silent, 'decide_route') == [] and [e for e in played["events"] if e["event"] == "error"]


def test_only_a_travel_route_turn_carries_a_route_id():
    actor = {"character_ref": "characters:character/" + str(uuid.uuid4()), "name": "Lyra"}
    body = {"actor": actor, "text": TEXT, "operation_id": str(uuid.uuid4())}
    assert TurnBody.model_validate(body | {"trigger": "travel_route", "route_id": ROUTE}).route_id == ROUTE
    for wrong in ({"trigger": "travel_route"}, {"route_id": ROUTE}, {"trigger": "travel_route", "route_id": "route/x"}):
        with pytest.raises(ValidationError):
            TurnBody.model_validate(body | wrong)


def test_the_ai_gm_traces_a_route_then_moves_the_journey_day_by_day():
    """Le MJ IA trace l'itinéraire vers un lieu (proposé puis validé), puis « jour suivant » jusqu'à l'arrivée ; opérations
    stables : un jour rejoué ne repart pas deux fois."""
    from rpg_gm_agents.table_dice import TableDice
    world = World()
    backend = TravelTable()
    svc = services_with([], backend, world)
    table = svc.table
    assert isinstance(table, TableDice)
    table.linked = lambda session_id: type('Link', (), {'table_session_id': TABLE})()
    traced = asyncio.run(table.trace_route('s', {'map_id': 'map/monde', 'to_place': 'location/port', 'pace': 'normal'}, 't1'))
    [proposal] = sent(backend, 'propose_route')
    assert proposal['to_place'] == 'location/port' and 'days' not in proposal
    assert sent(backend, 'decide_route')[-1]['decision'] == 'validate' and traced['status'] == 'validated'
    days = [asyncio.run(table.advance_travel('s', 't2')) for _ in range(3)]
    assert [d['status'] for d in days] == ['validated', 'validated', 'arrived'] and days[-1]['clock']['seconds'] == 3 * 86400
    operations = [args['operation_id'] for args in sent(backend, 'advance_travel')]
    assert len(set(operations)) == 3
    assert asyncio.run(table.advance_travel('s', 't3')) == {'advanced': False, 'reason': 'no_journey'}


def test_a_boat_route_is_validated_with_the_days_the_ai_gm_decides():
    """Voie d'eau : pas de durée des règles, le MJ IA la donne en validant ; sans elle, rien n'est envoyé."""
    world = World()
    pcs = [world.characters.add_pc(name="Lyra")]
    backend = TravelTable()
    backend.view = lambda base=backend.view: (lambda v: v | {'route': v['route'] | {'estimate': None, 'days': None,
                                                                                    'referral': 'vessel_speed'}})(base())
    svc = services_with([{"accept": True, "reason": "Le bac part à l'aube.", "days": 2}], backend, world)
    play(svc, pcs, ["Lyra"], turn())
    [decision] = sent(backend, 'decide_route')
    assert decision['decision'] == 'validate' and decision['days'] == 2
    silent = TravelTable()
    silent.view = backend.view
    svc = services_with([{"accept": True, "reason": "En route."}], silent, world)
    [played] = play(svc, pcs, ["Lyra"], turn())
    assert sent(silent, 'decide_route') == [] and [e for e in played["events"] if e["event"] == "error"]
