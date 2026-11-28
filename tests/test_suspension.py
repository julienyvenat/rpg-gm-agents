"""Suspension du MJ IA par l'hôte (console de la table, H-5), avec le faux fournisseur réactif : un MJ IA suspendu
ne joue aucun tour ; repris, il joue le tour suivant normalement. Seul un MJ de la campagne suspend ou reprend."""
import uuid

from rpg_gm_agents.llm.reactive import ReactiveFakeProvider
from tests.support.env import Env, parse_sse


def body():
    return {'operation_id': str(uuid.uuid4())}


def test_suspended_ai_gm_refuses_turns_until_the_host_resumes(tmp_path):
    env = Env(tmp_path, provider=ReactiveFakeProvider())
    sid = env.create_session().json()['id']
    assert env.client.get(f'/api/v1/sessions/{sid}', headers=env.h()).json()['suspended'] is False
    # Players never suspend nor resume the AI GM.
    for path in ('suspend', 'resume'):
        assert env.client.post(f'/api/v1/sessions/{sid}/{path}', json=body(), headers=env.h('ana')).status_code == 403
    suspended = env.client.post(f'/api/v1/sessions/{sid}/suspend', json=body(), headers=env.h())
    assert suspended.status_code == 200, suspended.text
    assert suspended.json()['suspended'] is True and suspended.json()['status'] == 'open'
    refused = env.turn(sid, 'Je regarde autour de moi', extra={'X-Characters-Token': env.ctoken()})
    assert refused.status_code == 409 and refused.json()['error']['details'] == [{'code': 'session_suspended'}]
    # A repeated suspension is harmless; delegation needs the linked table identity.
    again = body()
    assert env.client.post(f'/api/v1/sessions/{sid}/suspend', json=again, headers=env.h()).json()['suspended'] is True
    assert env.client.post(f'/api/v1/sessions/{sid}/suspend', json=again | {'subject_sub': 'user/mj'},
                           headers=env.h()).status_code == 403
    resumed = env.client.post(f'/api/v1/sessions/{sid}/resume', json=body(), headers=env.h())
    assert resumed.status_code == 200 and resumed.json()['suspended'] is False
    played = env.turn(sid, 'Je regarde autour de moi', extra={'X-Characters-Token': env.ctoken()})
    assert played.status_code == 200, played.text
    events = [frame['event'] for frame in parse_sse(played.text)]
    assert 'narration' in events and events[-1] == 'turn.completed'


def test_a_replayed_suspend_never_suspends_again_and_old_turns_still_replay(tmp_path):
    env = Env(tmp_path, provider=ReactiveFakeProvider())
    sid = env.create_session().json()['id']
    op = str(uuid.uuid4())
    played = env.turn(sid, 'Je salue le tavernier', op=op, extra={'X-Characters-Token': env.ctoken()})
    assert played.status_code == 200, played.text
    first = body()
    env.client.post(f'/api/v1/sessions/{sid}/suspend', json=first, headers=env.h())
    # The already played turn is replayed even while suspended; a new one is refused.
    replay = env.turn(sid, 'Je salue le tavernier', op=op, extra={'X-Characters-Token': env.ctoken()})
    assert replay.status_code == 200 and parse_sse(replay.text)[-1]['event'] == 'turn.completed'
    env.client.post(f'/api/v1/sessions/{sid}/resume', json=body(), headers=env.h())
    # A late retry of the first suspension (proxy, MCP client) does not suspend the AI GM again.
    again = env.client.post(f'/api/v1/sessions/{sid}/suspend', json=first, headers=env.h())
    assert again.status_code == 200 and again.json()['suspended'] is False
    assert env.client.post(f'/api/v1/sessions/{sid}/resume', json=first, headers=env.h()).status_code == 409
