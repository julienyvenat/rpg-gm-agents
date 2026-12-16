"""« Demander au MJ » avec le MJ IA (CDC Mesure des distances, lot 2, MD-14) : la table envoie un tour `range_request`, le MJ
IA tranche selon les règles et la fiche du personnage, puis répond par l'outil MCP `decide_range_request` de la table."""
import uuid

import pytest
from pydantic import ValidationError

from rpg_gm_agents.api.routes import TurnBody
from rpg_gm_agents.mcp_clients.backend import ToolResult
from rpg_gm_agents.testing.world import World
from tests.test_hidden_rolls import TABLE, play, services_with

REQUEST = 'range-request/' + str(uuid.uuid4())
TEXT = ("Lyra demande une exception de portée : viser Gobelin à 12 m avec Poigne électrique (portée 1,5 m). Accordez-la si une "
        "capacité ou la situation le justifie selon les règles, sinon refusez en expliquant pourquoi.")


class RangeTable:
    """Table double: records each MCP call, answers `decide_range_request` like rpg-table."""

    def __init__(self):
        self.calls = []

    async def call(self, tool, arguments, *, token, request_id):
        self.calls.append((tool, dict(arguments)))
        assert arguments['session_id'] == TABLE
        if tool == 'decide_range_request':
            return ToolResult(True, {'id': 'range-request/' + arguments['range_request_id'], 'decided_by': 'ai',
                                     'status': 'accepted' if arguments['accepted'] else 'refused', 'reason': arguments.get('reason')})
        return ToolResult(True, {'items': [], 'version': 3})


def decided(backend):
    return [args for tool, args in backend.calls if tool == 'decide_range_request']


def turn():
    return [{"text": TEXT, "actor": 0, "trigger": "range_request", "range_request_id": REQUEST}]


def test_ai_gm_grants_an_exception_an_ability_justifies():
    """Accord justifié par une capacité : le MJ IA lit la fiche du personnage, accepte et le dit ; aucun routeur, aucun
    arbitre, aucune narration inventée : la table lance le jet du joueur."""
    world = World()
    pcs = [world.characters.add_pc(name="Lyra")]
    backend = RangeTable()
    verdict = {"accept": True, "reason": "Le don Lanceur de sorts de guerre de Lyra allonge la portée de ses sorts de contact."}
    svc = services_with([verdict], backend, world)
    [played] = play(svc, pcs, ["Lyra"], turn())
    [sent] = decided(backend)
    assert sent['range_request_id'] == REQUEST.removeprefix('range-request/') and sent['accepted'] is True
    assert sent['reason'] == verdict['reason']
    names = [e["event"] for e in played["events"]]
    assert "intent" not in names and "narration" not in names and names[-1] == "turn.completed"
    [event] = [e for e in played["events"] if e["event"] == "range_request.decided"]
    assert event["data"] == {"range_request_id": REQUEST, "accepted": True, "reason": verdict["reason"]}
    assert event["visibility"] == "gm"  # the table shows the decision to the requesting player only
    # One model call, which saw the request and the character's sheet.
    [request] = svc.llm.provider.requests
    prompt = request.messages[-1].content
    assert "Gobelin à 12 m" in prompt and "Lyra" in prompt and "<sheet>" in prompt


def test_ai_gm_refuses_and_explains_why():
    world = World()
    pcs = [world.characters.add_pc(name="Lyra")]
    backend = RangeTable()
    verdict = {"accept": False, "reason": "Poigne électrique se lance au contact : aucune capacité de Lyra n’en allonge la portée."}
    svc = services_with([verdict], backend, world)
    [played] = play(svc, pcs, ["Lyra"], turn())
    [sent] = decided(backend)
    assert sent['accepted'] is False and sent['reason'] == verdict['reason']
    [event] = [e for e in played["events"] if e["event"] == "range_request.decided"]
    assert event["data"]["accepted"] is False and event["data"]["reason"] == verdict["reason"]


def test_a_refusal_without_reason_is_not_sent_and_the_request_waits():
    """MD-14 : un refus s'explique. Une réponse sans raison n'est pas envoyée : la demande reste en attente à la table."""
    world = World()
    pcs = [world.characters.add_pc(name="Lyra")]
    backend = RangeTable()
    svc = services_with([{"accept": False, "reason": "  "}], backend, world)
    [played] = play(svc, pcs, ["Lyra"], turn())
    assert decided(backend) == []
    assert [e for e in played["events"] if e["event"] == "error"]


def test_only_a_range_request_turn_carries_a_request_id():
    actor = {"character_ref": "characters:character/" + str(uuid.uuid4()), "name": "Lyra"}
    body = {"actor": actor, "text": TEXT, "operation_id": str(uuid.uuid4())}
    assert TurnBody.model_validate(body | {"trigger": "range_request", "range_request_id": REQUEST}).range_request_id == REQUEST
    for wrong in ({"trigger": "range_request"}, {"range_request_id": REQUEST}, {"trigger": "range_request", "range_request_id": "x"}):
        with pytest.raises(ValidationError):
            TurnBody.model_validate(body | wrong)
