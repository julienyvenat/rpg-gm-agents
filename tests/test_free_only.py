import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from rpg_gm_agents.config import Price, ROLES, Settings
from rpg_gm_agents.errors import ConfigError, LLMUnavailable
from rpg_gm_agents.llm.factory import make_client, make_provider
from rpg_gm_agents.llm.openai_compat import OpenAICompatProvider
from rpg_gm_agents.llm.types import LLMRequest, Message

MODEL = 'example/model:free'
SETTINGS = Settings(provider='openrouter', free_only=True, models={r: MODEL for r in ROLES},
                    prices={MODEL: Price(0, 0)}, api_keys={'openrouter': 'SECRET'})
REQUEST = LLMRequest(MODEL, [Message('user', 'hello')])


@pytest.mark.parametrize('overrides', [
    {'provider': 'openai'}, {'provider': 'fake'},
    {'models': {r: 'example/paid' for r in ROLES}},
    {'models': {'router': MODEL}}, {'prices': {}},
    {'prices': {MODEL: Price(0, 1)}}, {'prices': {MODEL: Price(float('nan'), 0)}},
    {'base_urls': {'openrouter': 'https://other.example/api/v1'}}, {'media_mode': 'images'},
])
def test_bad_free_settings_are_refused_even_with_an_injected_provider(overrides):
    settings = replace(SETTINGS, **overrides)
    with pytest.raises(ConfigError):
        make_provider(settings)
    with pytest.raises(ConfigError):
        make_client(settings, provider=object())


def test_environment_parses_and_validates_free_mode():
    env = {'LLM_PROVIDER': 'openrouter', 'GM_AGENTS_FREE_ONLY': 'true',
           'LLM_PRICES': json.dumps({MODEL: {'input': 0, 'output': 0}}),
           **{f'MODEL_{r.upper()}': MODEL for r in ROLES}}
    assert Settings.from_env(env).free_only
    for bad in ('yes', '1', 'maybe'):
        with pytest.raises(ConfigError):
            Settings.from_env({**env, 'GM_AGENTS_FREE_ONLY': bad})


@pytest.mark.parametrize('value', ['NaN', 'Infinity', '-1'])
def test_non_finite_or_negative_configured_prices_are_refused(value):
    with pytest.raises(ConfigError):
        Settings.from_env({'LLM_PRICES': '{"m":{"input":'+value+',"output":0}}'})


@pytest.mark.parametrize('cost', [None, 1, 'NaN', 'Infinity', -1, 'invalid'])
def test_unverified_or_nonzero_billing_never_returns_a_successful_response(cost):
    usage = {'prompt_tokens': 3, 'completion_tokens': 2}
    if cost is not None:
        usage['cost'] = cost
    def handler(request):
        return httpx.Response(200, json={'choices': [{'message': {'content': 'ok'}}], 'usage': usage})
    provider = make_provider(SETTINGS, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(LLMUnavailable) as error:
        asyncio.run(provider.complete(REQUEST))
    assert error.value.reason == 'free_only_cost_unverified'


def test_zero_price_restrictions_reach_the_wire_and_allow_zero_billed_response():
    bodies = []
    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={'model': MODEL, 'choices': [{'message': {'content': 'ok'}}],
                                      'usage': {'prompt_tokens': 3, 'completion_tokens': 2, 'cost': 0}})
    provider = make_provider(SETTINGS, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert asyncio.run(provider.complete(REQUEST)).content == 'ok'
    assert bodies[0]['provider'] == {'require_parameters': True, 'max_price': {'prompt': 0, 'completion': 0, 'request': 0}}
    assert bodies[0]['reasoning'] == {'enabled': False}
    assert 'models' not in bodies[0] and 'plugins' not in bodies[0]


@pytest.mark.parametrize('model', ['example/paid', 'openrouter/auto', 'example/paid:free?fallback=paid'])
def test_dynamic_paid_model_is_refused_before_http(model):
    def handler(request):
        pytest.fail('network must not be called')
    provider = OpenAICompatProvider('openrouter', 'SECRET', free_only=True,
                                  client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(ConfigError):
        asyncio.run(provider.complete(LLMRequest(model, [Message('user', 'hi')])))


def test_free_router_is_permitted_but_other_providers_remain_refused():
    provider = OpenAICompatProvider('openrouter', 'SECRET', free_only=True)
    assert provider.build_body(LLMRequest('openrouter/free', []))['provider']['max_price']['prompt'] == 0
    with pytest.raises(ConfigError):
        OpenAICompatProvider('openai', 'SECRET', free_only=True).build_body(REQUEST)


def test_free_queue_reauthorizes_after_waiting_before_network(monkeypatch):
    import time
    from unittest.mock import AsyncMock
    from rpg_gm_agents.llm.client import LLMClient
    from rpg_gm_agents.llm.budget import SessionBudget
    events = []
    async def wait(delay):
        events.append('wait')
    async def authorize():
        events.append('authorize')
        raise PermissionError('revoked')
    provider = type('Provider', (), {'name':'openrouter', 'complete':AsyncMock()})()
    client = LLMClient(provider, SETTINGS)
    client._free_next = time.monotonic()+1
    budget = SessionBudget(SETTINGS.limits).open_turn()
    budget.authorize = authorize
    monkeypatch.setattr('rpg_gm_agents.llm.client.asyncio.sleep', wait)
    with pytest.raises(PermissionError):
        asyncio.run(client.complete('router', [], budget))
    assert events == ['wait','authorize']
    provider.complete.assert_not_called()


@pytest.mark.parametrize('status', [429, 502, 503, 504])
def test_one_free_transient_retry_preserves_model_and_price_ceilings(monkeypatch, status):
    bodies, waits = [], []
    def handler(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(status, headers={'Retry-After':'5'})
        return httpx.Response(200,json={'choices':[{'message':{'content':'ok'}}],
                                       'usage':{'prompt_tokens':1,'completion_tokens':1,'cost':0}})
    async def wait(delay):
        waits.append(delay)
    monkeypatch.setattr('rpg_gm_agents.llm.client.asyncio.sleep',wait)
    provider = make_provider(SETTINGS,http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    from rpg_gm_agents.llm.budget import SessionBudget
    client = make_client(SETTINGS,provider=provider)
    assert asyncio.run(client.complete('router',REQUEST.messages,SessionBudget(SETTINGS.limits).open_turn())).content == 'ok'
    assert len(bodies) == 2 and bodies[0] == bodies[1] and 5 in waits


@pytest.mark.parametrize('retry_after,expected_calls', [('120',1), ('3',2)])
def test_free_retry_is_bounded_and_respects_long_cooldowns(monkeypatch,retry_after,expected_calls):
    seen = []
    def handler(request):
        seen.append(1)
        return httpx.Response(429,headers={'Retry-After':retry_after},text='SECRET must not escape')
    async def wait(delay):
        assert delay >= 0
    monkeypatch.setattr('rpg_gm_agents.llm.client.asyncio.sleep',wait)
    provider=make_provider(SETTINGS,http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    from rpg_gm_agents.llm.budget import SessionBudget
    client=make_client(SETTINGS,provider=provider)
    with pytest.raises(LLMUnavailable) as error:
        asyncio.run(client.complete('router',REQUEST.messages,SessionBudget(SETTINGS.limits).open_turn()))
    assert error.value.reason == 'llm_rate_limited' and len(seen) == expected_calls
    assert 'SECRET' not in str(error.value)


def test_revoked_during_retry_cannot_send_a_second_request(monkeypatch):
    from rpg_gm_agents.llm.budget import SessionBudget
    seen, revoked = [], []
    def handler(request):
        seen.append(1)
        return httpx.Response(429,headers={'Retry-After':'5'})
    async def wait(delay):
        if delay == 5:
            revoked.append(True)
    async def authorize():
        if revoked:
            raise PermissionError('revoked')
    monkeypatch.setattr('rpg_gm_agents.llm.client.asyncio.sleep',wait)
    provider=make_provider(SETTINGS,http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    budget=SessionBudget(SETTINGS.limits).open_turn();budget.authorize=authorize
    with pytest.raises(PermissionError):
        asyncio.run(make_client(SETTINGS,provider=provider).complete('router',[],budget))
    assert len(seen) == 1 and budget.reserved_tokens == 0


def test_free_spacing_survives_slow_authorization(monkeypatch):
    from rpg_gm_agents.llm.client import LLMClient
    from rpg_gm_agents.llm.budget import SessionBudget
    from rpg_gm_agents.llm.types import LLMResponse, Usage
    clock, starts = [100.0], []
    async def wait(delay):
        clock[0] += delay
    async def authorize():
        if not starts:
            clock[0] += 10
    class Provider:
        name = 'openrouter'
        async def complete(self, request):
            starts.append(clock[0])
            return LLMResponse(content='ok',model=MODEL,usage=Usage(1,1))
    monkeypatch.setattr('rpg_gm_agents.llm.client.asyncio.sleep',wait)
    monkeypatch.setattr('rpg_gm_agents.llm.client.time.monotonic',lambda: clock[0])
    client = LLMClient(Provider(), SETTINGS)
    async def exercise():
        for _ in range(2):
            budget = SessionBudget(SETTINGS.limits).open_turn()
            budget.authorize = authorize
            await client.complete('router', [], budget)
    asyncio.run(exercise())
    assert starts[1]-starts[0] >= 3.1-1e-9


def test_free_transient_retry_waits_retry_after_and_is_announced_once(monkeypatch):
    """ME-11 en mode gratuit : la panne HTTP n'est réessayée qu'une fois, après `Retry-After`, et le tour l'annonce."""
    from rpg_gm_agents.llm.budget import SessionBudget
    from rpg_gm_agents.llm.client import TurnSignals, provider_signal
    bodies, waits, signals = [], [], []
    def handler(request):
        bodies.append(1)
        if len(bodies) == 1:
            return httpx.Response(502, headers={'Retry-After':'5'})
        return httpx.Response(200,json={'choices':[{'message':{'content':'ok'}}],
                                       'usage':{'prompt_tokens':1,'completion_tokens':1,'cost':0}})
    async def wait(delay):
        waits.append(delay)
    monkeypatch.setattr('rpg_gm_agents.llm.client.asyncio.sleep',wait)
    provider = make_provider(SETTINGS,http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    client = make_client(SETTINGS,provider=provider)
    async def run():
        provider_signal.set(TurnSignals(emit=signals.append))
        return await client.complete('router',REQUEST.messages,SessionBudget(SETTINGS.limits).open_turn())
    assert asyncio.run(run()).content == 'ok'
    assert len(bodies) == 2 and 5 in waits and signals == ['provider.retrying']
