"""Mode démo du faux fournisseur (CDC Parcours, lot 4 ; PRS-7) : la partie de démo du hub se joue sans clé avec le faux
fournisseur réactif ; en production, il ne sert jamais une autre partie."""
import asyncio
from uuid import uuid4

import pytest
from sqlmodel import Session

from rpg_gm_agents.config import Limits, Price, Settings
from rpg_gm_agents.demo import is_demo
from rpg_gm_agents.errors import LLMUnavailable
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.types import Message
from rpg_gm_agents.table_bridge import Authority
from rpg_gm_agents.table_dice import TableLink
from tests.support.env import CAMPAIGN, Env, intent, parse_sse

LIMITS = Limits(max_tokens_per_turn=100_000, max_tokens_per_session=1_000_000, max_eur_per_turn=1.0,
                max_eur_per_session=10.0)


def ask(client, *, demo):
    budget = SessionBudget(LIMITS, demo=demo).open_turn()
    return asyncio.run(client.complete('narrator', [Message('user', 'Je pousse la porte du phare.')], budget))


def test_production_serves_the_fake_provider_to_the_demo_only():
    server = FakeProvider(['Réponse du fournisseur du serveur'])
    server.name = 'openrouter'
    client = LLMClient(server, Settings(provider='openrouter', env='production', models={'narrator': 'modele/x'},
                                        prices={'modele/x': Price(0.0, 0.0)}))
    demo = ask(client, demo=True)
    assert demo.content and server.requests == []  # la démo : le faux fournisseur réactif, sans clé ni appel au serveur
    assert client.calls[-1].provider == 'fake'
    assert ask(client, demo=False).content == 'Réponse du fournisseur du serveur'  # une vraie partie : le vrai fournisseur


def test_production_refuses_the_fake_provider_for_any_other_game():
    server = FakeProvider(['jamais servi'])  # faux fournisseur injecté malgré la garde du démarrage
    client = LLMClient(server, Settings(provider='fake', env='production'))
    with pytest.raises(LLMUnavailable) as refused:
        ask(client, demo=False)
    assert refused.value.reason == 'fake_in_production' and server.requests == []
    assert ask(client, demo=True).content  # la démo reste jouable


def linked_turn(env, context):
    sid = env.create_session().json()['id']
    with Session(env.services.engine) as db:
        db.add(TableLink(session_id=sid, table_session_id=str(uuid4()), campaign_ref=CAMPAIGN))
        db.commit()
    subject, ref = 'user/' + str(uuid4()), 'characters:character/' + env.pc

    async def authorize(principal, table_id, subject_sub=None, **kwargs):
        return Authority(subject_sub, 'player', context, {ref: subject}, 'stamp', 'Elarion')
    env.services.bridge.authorize = authorize
    auth = {'Authorization': 'Bearer ' + env.issuer.mint(sub='service/table', token_use='service', roles=['service'],
            scope=['gm-agents:run'], campaigns={CAMPAIGN: 'gm'})}
    response = env.client.post(f'/api/v1/sessions/{sid}/turns', headers=auth, json={
        'subject_sub': subject, 'actor': {'character_ref': ref, 'name': 'Elarion'}, 'text': 'Je pousse la porte',
        'mode': 'ai_gm', 'operation_id': str(uuid4())})
    env.drain()
    assert response.status_code == 200, response.text
    return [frame['event'] for frame in parse_sse(response.text)]


CONTEXT = {'campaign_ref': CAMPAIGN, 'universe_ref': 'codex:universe/aria', 'edition_id': 'dnd5e-srd-5.2.1'}


def test_hub_demo_context_makes_the_reactive_fake_play_the_campaign(tmp_path):
    env = Env(tmp_path)  # script vide : le fournisseur du serveur échouerait s'il était appelé
    events = linked_turn(env, CONTEXT | {'demo': True})
    assert 'turn.completed' in events and env.provider.requests == []
    assert is_demo(env.services.engine, CAMPAIGN)  # retenu pour la mémoire de campagne, qui joue hors des tours


def test_without_the_hub_demo_flag_the_server_provider_plays(tmp_path):
    env = Env(tmp_path)
    env.provider.push(intent('roleplay', 'says hello', None, 'dialogue'), 'Le gardien du phare vous salue.')
    events = linked_turn(env, CONTEXT | {'demo': 'yes'})  # seul `true` du hub vaut démo
    assert 'turn.completed' in events and env.provider.requests
    assert not is_demo(env.services.engine, CAMPAIGN)


def test_the_demo_never_asks_the_hub_for_a_designated_member():
    class Router:  # routage vers la clé d'un membre désigné (Fournisseurs d'IA, lots 2-3)
        asked = []

        async def route(self, session_id):
            self.asked.append(session_id)
            raise AssertionError('la démo ne passe pas par la clé d\'un membre')
    client = LLMClient(FakeProvider([]), Settings(provider='fake', env='production'))
    client.router = Router()
    assert ask(client, demo=True).content and Router.asked == []
