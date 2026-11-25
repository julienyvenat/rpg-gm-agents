"""A successful HTTP response may consume tokens even when its payload is invalid."""
import asyncio

import httpx
import pytest

from rpg_gm_agents.config import Limits, Price, ROLES, Settings
from rpg_gm_agents.errors import BudgetExceeded, InvalidModelOutput, LLMUnavailable
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.factory import make_client, make_provider
from rpg_gm_agents.llm.types import Message


def setup(response, *, free=True):
    model='example/model:free' if free else 'example/model'
    settings=Settings(provider='openrouter',free_only=free,models={r:model for r in ROLES},
        prices={model:Price(0,0) if free else Price(1,2)},api_keys={'openrouter':'UNIT-SECRET'},
        limits=Limits(max_tokens_per_session=20))
    requests=[]
    def handler(request):
        requests.append(request)
        return response
    provider=make_provider(settings,http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return make_client(settings,provider=provider),SessionBudget(settings.limits),requests


def malformed_tools():
    return httpx.Response(200,json={'usage':{'prompt_tokens':8,'completion_tokens':4,'cost':0},
        'choices':[{'message':{'tool_calls':[{'id':'call-1','function':{'name':'roll_dice','arguments':'{'}}]}}]})


@pytest.mark.parametrize('free',[True,False])
def test_malformed_success_response_is_charged_and_cannot_refund_session_tokens(free):
    client,budget,requests=setup(malformed_tools(),free=free)
    async def exercise():
        with pytest.raises(InvalidModelOutput):
            await client.complete('router',[Message('user','hello')],budget.open_turn(),max_tokens=30)
        assert budget.spent_tokens==12
        assert budget.spent_eur==pytest.approx(0 if free else .000016)
        assert budget.reserved_tokens==budget.reserved_eur==0
        with pytest.raises(BudgetExceeded):
            await client.complete('router',[Message('user','hello')],budget.open_turn(),max_tokens=30)
    asyncio.run(exercise())
    assert len(requests)==1


def test_unreadable_success_response_without_usage_consumes_its_reservation():
    client,budget,_=setup(httpx.Response(200,content=b'not-json'))
    async def exercise():
        with pytest.raises(InvalidModelOutput):
            await client.complete('router',[Message('user','hello')],budget.open_turn(),max_tokens=30)
        assert budget.spent_tokens==20 and budget.reserved_tokens==0
    asyncio.run(exercise())


def test_explicit_http_rejection_still_releases_the_reservation():
    client,budget,requests=setup(httpx.Response(429),free=False)
    async def exercise():
        with pytest.raises(LLMUnavailable):
            await client.complete('router',[Message('user','hello')],budget.open_turn(),max_tokens=30)
        assert budget.spent_tokens==budget.reserved_tokens==0
    asyncio.run(exercise())
    assert len(requests)==1


@pytest.mark.parametrize('count',[-1,True,1.5,'8',None,2**100])
def test_invalid_provider_usage_cannot_reduce_spend_or_overflow(count):
    client,budget,_=setup(httpx.Response(200,json={
        'usage':{'prompt_tokens':count,'completion_tokens':4,'cost':0},
        'choices':[{'message':{'content':'hello'}}]}))
    async def exercise():
        with pytest.raises(InvalidModelOutput) as caught:
            await client.complete('router',[Message('user','hello')],budget.open_turn(),max_tokens=30)
        assert caught.value.details==[{'code':'invalid_model_output'}]
        assert budget.spent_tokens==20 and budget.reserved_tokens==0
    asyncio.run(exercise())


@pytest.mark.parametrize('cost',[None,True,0.01])
def test_unverified_free_billing_still_charges_declared_tokens(cost):
    client,budget,_=setup(httpx.Response(200,json={
        'usage':{'prompt_tokens':8,'completion_tokens':4,'cost':cost},
        'choices':[{'message':{'content':'hello'}}]}))
    async def exercise():
        with pytest.raises(LLMUnavailable) as caught:
            await client.complete('router',[Message('user','hello')],budget.open_turn(),max_tokens=30)
        assert caught.value.details==[{'code':'free_only_cost_unverified'}]
        assert budget.spent_tokens==12 and budget.reserved_tokens==0
    asyncio.run(exercise())


def test_unusable_response_over_budget_records_actual_usage_before_refusing():
    response=malformed_tools().json()
    response['usage']['prompt_tokens']=30
    client,budget,_=setup(httpx.Response(200,json=response))
    async def exercise():
        with pytest.raises(BudgetExceeded):
            await client.complete('router',[Message('user','hello')],budget.open_turn(),max_tokens=30)
        assert budget.spent_tokens==34 and budget.reserved_tokens==0
    asyncio.run(exercise())
