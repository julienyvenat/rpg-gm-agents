import json
import uuid
from dataclasses import replace

import pytest
from sqlmodel import Session, select

from rpg_gm_agents.config import Price, ROLES, Settings
from rpg_gm_agents.db import GameSession, TurnModelSnapshot, make_engine
from rpg_gm_agents.errors import ConfigError, Conflict, ValidationFailed
from rpg_gm_agents.model_selection import resolve_models, set_choice
from tests.support.env import Env, intent, parse_sse

BASE = 'test/default:free'
ALT = 'test/alternative:free'
CID = str(uuid.uuid4())
CAMP = 'campaign/' + CID
SETTINGS = Settings(provider='openrouter', free_only=True, models={r: BASE for r in ROLES},
                    prices={BASE: Price(0, 0), ALT: Price(0, 0)}, model_choices=((ALT, 'Alternative'),))


def test_selection_compare_and_swap_reset_and_unavailable_are_explicit():
    engine = make_engine('sqlite://')
    first = set_choice(engine, SETTINGS, CAMP, ALT, 0)
    assert first['version'] == 1 and first['effective_model_id'] == ALT
    for version in (0, 5):
        with pytest.raises(Conflict):
            set_choice(engine, SETTINGS, CAMP, None, version)
    with pytest.raises(ValidationFailed):
        set_choice(engine, SETTINGS, CAMP, 'test/paid', 1)
    with Session(engine) as db:
        assert resolve_models(db, SETTINGS, CAMP) == ({r: ALT for r in ROLES}, 1)
        with pytest.raises(ValidationFailed):
            resolve_models(db, replace(SETTINGS, model_choices=()), CAMP)
    result = set_choice(engine, SETTINGS, CAMP, None, 1)
    assert result['version'] == 2 and result['server_default'] and result['effective_model_id'] == BASE


@pytest.mark.parametrize('over', [
    {'free_only': False}, {'provider': 'openai'}, {'prices': {ALT: Price(0, 1)}},
    {'model_choices': (('test/paid', 'Paid'),)}, {'model_choices': ((ALT, 'One'), (ALT, 'Two'))},
    {'base_urls': {'openrouter': 'https://example.com'}},
])
def test_bad_catalogue_configuration_is_rejected(over):
    with pytest.raises(ConfigError):
        replace(SETTINGS, **over).validate_model_choices()


def test_env_catalogue_is_bounded_and_validated():
    env = {'LLM_PROVIDER': 'openrouter', 'GM_AGENTS_FREE_ONLY': 'true',
           'LLM_PRICES': json.dumps({BASE: {'input': 0, 'output': 0}, ALT: {'input': 0, 'output': 0}}),
           **{'MODEL_' + role.upper(): BASE for role in ROLES},
           'GM_AGENTS_MODEL_CHOICES': json.dumps([{'id': ALT, 'label': 'Alternative'}])}
    assert Settings.from_env(env).model_choices == ((ALT, 'Alternative'),)
    for bad in ['{}', '[{"id":1,"label":"X"}]', '[{"id":"x","label":"X","key":"secret"}]']:
        with pytest.raises(ConfigError):
            Settings.from_env({**env, 'GM_AGENTS_MODEL_CHOICES': bad})


def test_api_requires_current_gm_scope_and_optimistic_version(tmp_path):
    e = Env(tmp_path)
    e.services.settings = SETTINGS
    e.membership.table.update({('user/mj', CAMP): 'gm', ('user/ana', CAMP): 'player'})
    url = '/api/v1/campaigns/' + CID + '/model'
    def headers(who='mj', role='gm', scope='gm-agents:write'):
        return e.h(who, campaigns={CAMP: role}, scope=(scope,))
    assert e.client.get(url).status_code == 401
    assert e.client.get(url, headers=headers(scope='gm-agents:read')).json()['version'] == 0
    body = {'model_id': ALT, 'expected_version': 0}
    assert e.client.put(url, json=body, headers=headers('ana', 'player')).status_code == 403
    assert e.client.put(url, json=body, headers=headers(scope='gm-agents:read')).status_code == 403
    assert e.client.put(url, json=body, headers=headers()).status_code == 200
    assert e.client.put(url, json=body, headers=headers()).status_code == 409
    e.membership.table[('user/mj', CAMP)] = 'player'
    assert e.client.put(url, json={'model_id': None, 'expected_version': 1}, headers=headers()).status_code == 403
    e.client.__exit__(None, None, None)


def test_running_turn_uses_frozen_snapshot_and_replay_never_reexecutes(tmp_path):
    e = Env(tmp_path, script=[intent('ignore')])
    sid = e.create_session().json()['id']
    e.services.settings = e.services.turns.settings = e.services.llm.settings = SETTINGS
    with Session(e.services.engine) as db:
        game = db.get(GameSession, sid)
        game.campaign_ref = CAMP
        db.add(game)
        db.commit()
    e.membership.table[('user/mj', CAMP)] = 'gm'
    set_choice(e.services.engine, SETTINGS, CAMP, ALT, 0)
    original = e.services.turns._create_turn
    def allocate(req):
        result = original(req)
        set_choice(e.services.engine, SETTINGS, CAMP, None, 1)
        return result
    e.services.turns._create_turn = allocate
    op = str(uuid.uuid4())
    response = e.turn(sid, op=op, extra=e.h(campaigns={CAMP: 'gm'}))
    assert response.status_code == 200
    events = parse_sse(response.text)
    assert events[0]['data']['models']['router'] == ALT
    assert e.services.llm.calls[0].model == ALT
    with Session(e.services.engine) as db:
        snap = db.exec(select(TurnModelSnapshot)).one()
        assert snap.models['narrator'] == ALT and snap.choice_version == 1
    before = len(e.services.llm.calls)
    replay = e.turn(sid, op=op, extra=e.h(campaigns={CAMP: 'gm'}))
    assert replay.text == response.text and len(e.services.llm.calls) == before
    e.client.__exit__(None, None, None)
