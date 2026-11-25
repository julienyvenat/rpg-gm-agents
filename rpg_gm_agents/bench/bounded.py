"""Live bench with one shared spending reservation across every trial, including architect.

Run as a module, using the existing environment. Reports never contain credentials.
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from rpg_gm_agents.bench import report, runner
from rpg_gm_agents.bench.scenarios import SCENARIOS
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.errors import BudgetExceeded
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.types import Usage


def input_reservation(request, provider):
    # Standard byte-token encodings cannot produce more text tokens than UTF-8
    # bytes. Include the complete wire schema (strict-schema expansion too),
    # plus 4096 tokens for provider framing. This deliberately over-reserves;
    # chars/3, used for ordinary application estimates, is not an upper bound.
    payload = provider.build_body(request) if hasattr(provider, 'build_body') else asdict(request)
    return len(json.dumps(payload, ensure_ascii=False).encode('utf-8'))+4096


class SpendingGuard:
    def __init__(self, max_eur: float):
        if not math.isfinite(max_eur) or max_eur <= 0:
            raise ValueError('max_eur must be finite and positive')
        self.budget = SessionBudget(Limits(10**12, 10**12, max_eur, max_eur))
        self.stopped = False

    def wrap(self, inner, settings):
        guard = self

        class GuardedProvider:
            name = inner.name

            async def complete(self, request):
                if guard.stopped:
                    raise BudgetExceeded(reason='bench_total_budget')
                turn = guard.budget.open_turn()
                estimate = input_reservation(request, inner)
                try:
                    reservation = turn.reserve(settings.prices.get(request.model), estimate, request.max_tokens)
                except BudgetExceeded:
                    guard.stopped = True
                    raise
                if reservation.max_tokens != request.max_tokens:
                    # Do not silently change the quality experiment near the cap.
                    turn.cancel(reservation)
                    guard.stopped = True
                    raise BudgetExceeded(reason='bench_total_budget')
                worst = Usage(reservation.est_input, reservation.max_tokens)
                try:
                    response = await inner.complete(request)
                except BaseException:
                    # Timeout/cancellation/provider failure may still have been billed.
                    turn.record(reservation, worst)
                    raise
                usage = response.usage
                try:
                    turn.record(reservation, usage if usage and usage.total > 0 else worst)
                except BudgetExceeded:
                    guard.stopped = True
                    raise
                return response

        return GuardedProvider()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--max-eur', type=float, default=0.12)
    parser.add_argument('--repeats', type=int, default=5)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--scenario', action='append')
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error('--repeats must be positive')
    settings = Settings.from_env()
    if settings.provider == 'fake':
        parser.error('a real provider is required')
    scenarios = [s for s in SCENARIOS if not s.fake_only and not s.seed_dependent
                 and (not args.scenario or s.id in args.scenario)]
    if not scenarios or args.scenario and set(args.scenario) - {s.id for s in scenarios}:
        parser.error('unknown or non-live scenario')
    guard = SpendingGuard(args.max_eur)
    variant = runner.Variant('configured-test-model', mode='live', env={'GM_AGENTS_MEDIA': 'off'}, limits={
        'max_eur': 0.03, 'max_tokens': 150_000, 'max_latency_ms': 180_000, 'max_calls': 40})
    make_provider = runner.make_provider
    outcomes = []
    args.report.mkdir(parents=True, exist_ok=True)

    def save():
        summary = report.summarize(outcomes)
        summary['execution'] = {
            'expected_trials': len(scenarios)*args.repeats, 'completed_trials': len(outcomes),
            'budget_stopped': guard.stopped, 'max_eur': args.max_eur,
            'charged_eur_including_uncertain_calls': guard.budget.spent_eur,
            'provider': settings.provider, 'models': dict(settings.models), 'media_mode': 'off',
            'prices_eur_per_million': {k: asdict(v) for k, v in settings.prices.items()},
            'world': 'in-memory MCP fixtures; real LLM; no production changes',
        }
        (args.report/'report.json').write_text(report.to_json(summary))
        (args.report/'report.md').write_text(report.to_markdown(summary))
        (args.report/'outcomes.json').write_text(json.dumps([asdict(o) for o in outcomes], ensure_ascii=False, indent=2))

    with patch.object(runner, 'make_provider', lambda s: guard.wrap(make_provider(s), s)):
        for repeat in range(args.repeats):
            for scenario in scenarios:
                outcome = runner.run_one(scenario, variant, repeat)
                outcomes.append(outcome)
                save()
                print(f'{repeat+1}/{args.repeats} {scenario.id}: {"PASS" if outcome.passed else "FAIL"} '
                      f'charged={guard.budget.spent_eur:.6f}EUR', flush=True)
                if guard.stopped:
                    return 3
    return 0 if all(o.passed for o in outcomes) else 1


if __name__ == '__main__':
    raise SystemExit(main())
