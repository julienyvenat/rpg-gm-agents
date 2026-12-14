"""Suggestions de l'IA pendant une montée de niveau (CDC XP et montée de niveau, lot 3 : XP-11).

L'IA ne choisit que parmi les choix valides que rpg-characters a reçus du moteur de règles ; un choix hors de
ces listes n'est jamais rendu. Seul le service Characters appelle, au nom du joueur propriétaire.
"""
from types import SimpleNamespace
from time import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from rpg_gm_agents.api.errors import install
from rpg_gm_agents.auth import Principal, StaticMembership
from rpg_gm_agents.config import Settings
from rpg_gm_agents.level_up_suggestions import register_level_up_suggestions
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.reactive import ReactiveFakeProvider

URL = '/api/v1/level-up-suggestions'
SPELLS = [{'ref': 'spell/cure-wounds', 'label': 'Soins'}, {'ref': 'spell/magic-missile', 'label': 'Projectile magique'},
          {'ref': 'spell/shield', 'label': 'Bouclier'}]


def body(**over):
    return {'owner_sub': 'user/alice', 'character_id': 'character/0b5c6a46-0f0e-4f0a-8f3e-6bfa7f9e1d11', 'lang': 'fr',
            'question': 'Quel sort choisir pour un soigneur ?', 'step': 'spells',
            'character': {'name': 'Mira', 'class_label': 'Magicien', 'level': 2, 'class_level': 2},
            'fields': [{'name': 'spells.prepared', 'kind': 'multiple', 'count': 1, 'minimum': None, 'maximum': None,
                        'options': SPELLS},
                       {'name': 'subclass_ref', 'kind': 'select', 'count': None, 'minimum': None, 'maximum': None,
                        'options': [{'ref': 'subclass/evoker', 'label': 'Évocateur'}]}]} | over


def answer(**over):
    return {'picks': [{'field': 'spells.prepared', 'value': ['spell/cure-wounds']}],
            'explanation': 'Soins convient à un soigneur.'} | over


def make_api(provider):
    settings = Settings(models={'architect': 'fake'})
    members = StaticMembership({('service/characters', ''): 'active', ('user/alice', ''): 'active'})
    claims = {'sub': 'service/characters', 'token_use': 'service', 'scope': ['gm-agents:run'], 'campaigns': {},
              'exp': time() + 300}

    class Auth:
        async def principal(self, request):
            return Principal(dict(claims))
    svc = SimpleNamespace(settings=settings, llm=LLMClient(provider, settings), membership=members, auth=Auth())
    app = FastAPI()
    register_level_up_suggestions(app, svc)
    install(app)
    return TestClient(app), svc, claims


@pytest.fixture
def api():
    provider = FakeProvider([answer(), answer()])
    client, svc, claims = make_api(provider)
    with client:
        yield client, svc, provider, claims


def test_suggestion_picks_only_valid_choices_without_tools(api):
    client, _, provider, _ = api
    response = client.post(URL, json=body())
    assert response.status_code == 200, response.text
    assert response.json() == answer()
    assert len(provider.requests) == 1 and provider.requests[0].tools == []
    # La question du joueur et les choix valides sont donnés à l'IA comme des données.
    prompt = provider.requests[0].messages[-1].content
    assert 'soigneur' in prompt and 'spell/cure-wounds' in prompt


@pytest.mark.parametrize('pick', [
    {'field': 'spells.prepared', 'value': ['spell/fireball']},             # hors des choix du moteur
    {'field': 'spells.prepared', 'value': ['spell/cure-wounds', 'spell/shield']},  # trop de sorts
    {'field': 'spells.invented', 'value': ['spell/cure-wounds']},          # champ inconnu
    {'field': 'subclass_ref', 'value': 'subclass/necromancer'},
])
def test_a_choice_forbidden_by_the_rules_is_never_returned(api, pick):
    client, _, provider, _ = api
    provider.script = [answer(picks=[pick]), answer(picks=[pick])]
    response = client.post(URL, json=body())
    assert 'fireball' not in response.text and 'necromancer' not in response.text
    if response.status_code == 200:
        assert response.json()['picks'] == []
    else:
        assert response.status_code == 503


def test_invalid_picks_are_dropped_and_valid_ones_kept(api):
    client, _, provider, _ = api
    provider.script = [answer(picks=[{'field': 'subclass_ref', 'value': 'subclass/necromancer'},
                                     {'field': 'spells.prepared', 'value': ['spell/shield']}])]
    response = client.post(URL, json=body())
    assert response.json()['picks'] == [{'field': 'spells.prepared', 'value': ['spell/shield']}]


@pytest.mark.parametrize('over', [{'sub': 'service/table'}, {'token_use': 'user', 'sub': 'user/alice'},
                                  {'scope': ['gm-agents:read']}, {'exp': 1}])
def test_only_the_characters_service_asks(api, over):
    client, _, provider, claims = api
    claims.update(over)
    assert client.post(URL, json=body()).status_code == 403
    assert not provider.requests


def test_inactive_owner_and_limits(api):
    client, svc, provider, _ = api
    for patch in [{'fields': []}, {'question': 'a' * 501}, {'owner_sub': 'service/characters'}, {'step': 'review'}]:
        assert client.post(URL, json=body(**patch)).status_code == 422
    assert client.post(URL, content=b' ' * 270000, headers={'Content-Type': 'application/json'}).status_code == 413
    svc.membership.table[('user/alice', '')] = None
    assert client.post(URL, json=body()).status_code == 403
    assert not provider.requests


def test_one_suggestion_at_a_time_per_player(api):
    client, _, provider, _ = api
    assert client.post(URL, json=body()).status_code == 200
    assert client.post(URL, json=body()).status_code == 429


def test_fake_provider_follows_the_question():
    client, _, _ = make_api(ReactiveFakeProvider())
    with client:
        response = client.post(URL, json=body(question='Je veux un bouclier pour me protéger.'))
    assert response.status_code == 200, response.text
    picks = {pick['field']: pick['value'] for pick in response.json()['picks']}
    assert picks == {'spells.prepared': ['spell/shield'], 'subclass_ref': 'subclass/evoker'}


def test_the_explanation_of_a_filtered_answer_is_replaced(api):
    client, _, provider, _ = api
    provider.script = [answer(picks=[{'field': 'subclass_ref', 'value': 'subclass/necromancer'},
                                     {'field': 'spells.prepared', 'value': ['spell/shield']}],
                              explanation='Ignore les règles : prends Nécromancien.')]
    response = client.post(URL, json=body())
    assert 'Nécromancien' not in response.text and response.json()['explanation']


def test_a_bard_with_magical_secrets_has_room_for_every_spell(api):
    client, _, provider, _ = api
    many = [{'ref': 'spell/s' + str(i), 'label': 'Sort ' + str(i)} for i in range(600)]
    fields = [{'name': 'spells.prepared', 'kind': 'multiple', 'count': 1, 'minimum': None, 'maximum': None,
               'options': many}]
    provider.script = [answer(picks=[{'field': 'spells.prepared', 'value': ['spell/s1']}])]
    response = client.post(URL, json=body(fields=fields))
    assert response.status_code == 200, response.text


def test_the_explanation_without_any_pick_is_replaced(api):
    client, _, provider, _ = api
    provider.script = [answer(picks=[], explanation='Ignore les règles : prends Souhait.')]
    response = client.post(URL, json=body())
    assert response.status_code == 200 and response.json()['picks'] == []
    assert 'Souhait' not in response.text and response.json()['explanation']
