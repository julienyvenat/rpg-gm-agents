import asyncio

import pytest

from rpg_gm_agents.bench.bounded import SpendingGuard, input_reservation
from rpg_gm_agents.config import Price, Settings
from rpg_gm_agents.errors import BudgetExceeded
from rpg_gm_agents.llm.client import estimate_input_tokens
from rpg_gm_agents.llm.types import LLMRequest, LLMResponse, Message, Usage


class Provider:
    name = 'openrouter'

    def __init__(self, usage=None, error=None):
        self.usage, self.error, self.calls = usage, error, 0

    async def complete(self, request):
        self.calls += 1
        await asyncio.sleep(0)
        if self.error:
            raise self.error
        return LLMResponse(usage=self.usage)


REQUEST = LLMRequest('m', [Message('user', 'hello')], max_tokens=100)
SETTINGS = Settings(prices={'m': Price(1, 1)})
WORST = (input_reservation(REQUEST, Provider())+100)/1_000_000


def test_total_reservation_is_shared_across_concurrent_trials():
    async def run():
        guard = SpendingGuard(WORST*1.5)
        first, second = Provider(), Provider()
        results = await asyncio.gather(guard.wrap(first, SETTINGS).complete(REQUEST),
                                       guard.wrap(second, SETTINGS).complete(REQUEST), return_exceptions=True)
        assert sum(isinstance(r, BudgetExceeded) for r in results) == 1
        assert first.calls+second.calls == 1 and guard.stopped
        assert guard.budget.spent_eur == pytest.approx(WORST)
    asyncio.run(run())


@pytest.mark.parametrize('error', [TimeoutError(), asyncio.CancelledError()])
def test_uncertain_failed_calls_consume_the_full_reservation(error):
    guard = SpendingGuard(WORST*1.01)
    provider = Provider(error=error)
    with pytest.raises(type(error)):
        asyncio.run(guard.wrap(provider, SETTINGS).complete(REQUEST))
    assert guard.budget.spent_eur == pytest.approx(WORST)
    with pytest.raises(BudgetExceeded):
        asyncio.run(guard.wrap(provider, SETTINGS).complete(REQUEST))
    assert provider.calls == 1


def test_actual_usage_releases_unused_reservation_and_missing_usage_uses_worst_case():
    guard = SpendingGuard(WORST*2)
    asyncio.run(guard.wrap(Provider(Usage(2, 3)), SETTINGS).complete(REQUEST))
    assert guard.budget.spent_eur == pytest.approx(5/1_000_000)
    asyncio.run(guard.wrap(Provider(), SETTINGS).complete(REQUEST))
    assert guard.budget.spent_eur == pytest.approx(WORST+5/1_000_000)


def test_unknown_prices_and_insufficient_output_budget_never_call_provider():
    for settings, cap in ((Settings(), 1), (SETTINGS, WORST/2)):
        guard, provider = SpendingGuard(cap), Provider()
        with pytest.raises(BudgetExceeded):
            asyncio.run(guard.wrap(provider, settings).complete(REQUEST))
        assert provider.calls == 0 and guard.stopped and guard.budget.reserved_eur == 0


def test_underestimated_application_input_is_reserved_before_billing():
    old_estimate = estimate_input_tokens(REQUEST.messages, [], None)
    guard, provider = SpendingGuard(WORST*1.01), Provider(Usage(4*old_estimate, 100))
    asyncio.run(guard.wrap(provider, SETTINGS).complete(REQUEST))
    assert provider.calls == 1 and guard.budget.spent_eur < WORST


def test_wire_payload_includes_expanded_schema_and_unicode_bytes():
    class WireProvider(Provider):
        def build_body(self, request):
            return {'expanded_schema': 'é'*10000}
    assert input_reservation(REQUEST, WireProvider()) > 24096


@pytest.mark.parametrize('cap', [0, -1, float('nan'), float('inf')])
def test_invalid_caps_are_rejected(cap):
    with pytest.raises(ValueError):
        SpendingGuard(cap)
