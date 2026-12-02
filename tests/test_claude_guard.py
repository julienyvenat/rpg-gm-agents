"""Plafonds du crédit Claude API, bascule sur le faux fournisseur réactif et alertes (CDC Claude API, lot 3).

Aucun appel réseau : l'API Claude et Paperclip sont simulées. Les plafonds et le budget sont réduits pour le test.
"""
import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest
from pydantic import BaseModel
from sqlmodel import Session, select

from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.costs import CostLedger, current_month, month_report, render_report
from rpg_gm_agents.db import LLMBudgetAlertRow, LLMCostRow, LLMFallbackRow, make_engine
from rpg_gm_agents.errors import ConfigError, LLMUnavailable
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.guard import ClaudeGuard, PaperclipNotifier
from rpg_gm_agents.llm.types import Message
from tests.test_claude_api import MODEL, PRICE, Wire, message, provider

ONE_CENT = {"input_tokens": 100_000, "output_tokens": 0}  # 100 000 jetons d'entrée Haiku : 0,01 $


def run(coro):
    return asyncio.run(coro)


def turn():
    return SessionBudget(Limits(10_000_000, 100_000_000, 100.0, 1000.0)).new_turn()


def ok(usage=None):
    return 200, message([{"type": "text", "text": "réponse Claude"}], usage=usage)


def client(wire, engine, *, run_budget=2.0, daily=20.0, monthly=100.0, notify=None, run_label="recette-1"):
    settings = Settings(provider="anthropic", models={"router": MODEL, "narrator": MODEL}, prices={MODEL: PRICE},
                        cost_run=run_label)
    llm = LLMClient(provider(wire), settings)
    llm.on_call = CostLedger(engine, run_label)
    llm.guard = ClaudeGuard(engine, run_budget=run_budget, daily_budget=daily, monthly_budget=monthly, notify=notify)
    return llm


def say(llm, text="Je regarde autour de moi."):
    return run(llm.complete("narrator", [Message("system", "Tu es le narrateur."), Message("user", text)], turn()))


def talk(llm, times=1):
    """Appels puis remise des alertes en tâche de fond, dans la même boucle."""
    async def go():
        for _ in range(times):
            await llm.complete("narrator", [Message("system", "Tu es le narrateur."), Message("user", "u")], turn())
        await llm.guard.drain()
    run(go())


def seed(engine, cost, *, run_label="autre-lancement", when=None, provider_name="anthropic"):
    with Session(engine) as s:
        s.add(LLMCostRow(run=run_label, provider=provider_name, model=MODEL, role="narrator", cost=cost,
                         created_at=when or datetime.now(timezone.utc)))
        s.commit()


def fallbacks(engine):
    with Session(engine) as s:
        return [(r.run, r.role, r.reason) for r in s.exec(select(LLMFallbackRow).order_by(LLMFallbackRow.id)).all()]


# --- Plafonds : bascule sans erreur, visible dans le suivi (CA-5 à CA-8, CA-10) ------------------------------------

def test_a_very_low_run_cap_falls_back_to_the_reactive_fake_without_error():
    engine = make_engine("sqlite://")
    wire = Wire()  # aucune réponse prévue : la vraie API ne doit pas être appelée
    llm = client(wire, engine, run_budget=0.000001)
    resp = say(llm)
    assert resp.content and resp.model == "fake-reactive"
    assert wire.requests == []
    assert fallbacks(engine) == [("recette-1", "narrator", "run_cap")]


def test_the_run_cap_stops_real_calls_for_the_rest_of_the_launch():
    engine = make_engine("sqlite://")
    wire = Wire(ok(ONE_CENT))
    llm = client(wire, engine, run_budget=0.0102)
    assert say(llm).content == "réponse Claude"
    assert say(llm).model == "fake-reactive"  # 0,01 $ dépensé : le pire cas suivant dépasserait 0,0102 $
    assert say(llm).model == "fake-reactive"
    assert len(wire.requests) == 1
    assert [r for _, _, r in fallbacks(engine)] == ["run_cap", "run_cap"]


def test_the_daily_cap_is_lifted_the_next_day():
    engine = make_engine("sqlite://")
    seed(engine, 20.0)
    llm = client(Wire(ok()), engine, daily=20.0, monthly=1000.0)
    assert say(llm).model == "fake-reactive"
    with Session(engine) as s:  # le lendemain : la dépense d'hier ne compte plus pour le jour
        for row in s.exec(select(LLMCostRow)).all():
            row.created_at = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0) \
                if datetime.now(timezone.utc).day > 1 else datetime(2026, 1, 1, tzinfo=timezone.utc)
            s.add(row)
        s.commit()
    assert say(llm).content == "réponse Claude"


def test_structured_calls_fall_back_with_a_valid_answer():
    class Route(BaseModel):
        intent: str

    engine = make_engine("sqlite://")
    llm = client(Wire(), engine, run_budget=0.000001)
    out = run(llm.structured("router", [Message("user", "J'attaque le gobelin.")], Route, turn()))
    assert isinstance(out, Route)


def test_the_daily_cap_counts_every_launch_of_the_day():
    engine = make_engine("sqlite://")
    seed(engine, 19.9999995)  # un autre lancement du jour a presque tout dépensé
    seed(engine, 50.0, when=datetime(2026, 1, 1, tzinfo=timezone.utc))  # hier ne compte pas
    seed(engine, 50.0, provider_name="openrouter")  # un autre fournisseur ne compte pas
    llm = client(Wire(), engine, daily=20.0, monthly=1000.0)
    assert say(llm).model == "fake-reactive"
    assert fallbacks(engine) == [("recette-1", "narrator", "day_cap")]


def test_the_monthly_budget_is_never_exceeded():
    engine = make_engine("sqlite://")
    seed(engine, 99.9999995, when=datetime.now(timezone.utc).replace(day=1, hour=0, minute=0))
    llm = client(Wire(), engine, daily=1000.0, monthly=100.0)
    assert say(llm).model == "fake-reactive"
    assert fallbacks(engine)[0][2] == "month_cap"


def test_caps_hold_for_concurrent_calls():
    engine = make_engine("sqlite://")
    wire = Wire(*[ok() for _ in range(5)])
    llm = client(wire, engine, run_budget=0.0012)  # le pire cas d'un appel (~0,0005 $) : deux appels au plus

    async def five():
        msgs = [Message("user", "u")]
        return await asyncio.gather(*(llm.complete("router", msgs, turn()) for _ in range(5)))
    models = [r.model for r in run(five())]
    assert models.count("fake-reactive") >= 3 and len(wire.requests) <= 2


# --- Erreurs de l'API : bascule aussi (exigence de robustesse, décision du 01/12) ----------------------------------

@pytest.mark.parametrize("status,reason", [(429, "api_rate_limited"), (529, "api_unavailable"), (500, "api_unavailable")])
def test_an_api_outage_or_rate_limit_falls_back_without_error(status, reason):
    engine = make_engine("sqlite://")
    wire = Wire((status, {"type": "error", "error": {"type": "overloaded_error", "message": "x"}}))
    llm = client(wire, engine)
    assert say(llm).model == "fake-reactive"
    assert say(llm).model == "fake-reactive"  # pause après une panne : pas de nouvel appel tout de suite
    assert len(wire.requests) == 1
    assert [r for _, _, r in fallbacks(engine)] == [reason, reason]


def test_the_api_is_tried_again_after_the_pause():
    engine = make_engine("sqlite://")
    wire = Wire((429, {"type": "error", "error": {"type": "rate_limit_error", "message": "x"}}), ok())
    llm = client(wire, engine)
    now = [1000.0]
    llm.guard.clock = lambda: now[0]
    assert say(llm).model == "fake-reactive"
    now[0] += llm.guard.pause_s + 1
    assert say(llm).content == "réponse Claude"


def test_a_rejected_key_is_still_an_error():
    engine = make_engine("sqlite://")
    wire = Wire((401, {"type": "error", "error": {"type": "authentication_error", "message": "x"}}))
    llm = client(wire, engine)
    with pytest.raises(LLMUnavailable) as err:
        say(llm)
    assert err.value.reason == "llm_rejected" and fallbacks(engine) == []


def test_fake_and_other_providers_have_no_guard(monkeypatch):
    from rpg_gm_agents.services import build_services
    from tests.test_claude_api import SECRET
    engine = make_engine("sqlite://")
    settings = Settings(provider="anthropic", models={"router": MODEL}, prices={MODEL: PRICE}, run_budget=3.0,
                        daily_budget=7.0, monthly_budget=50.0, api_keys={"anthropic": SECRET})
    llm = LLMClient(provider(Wire()), settings)
    build_services(settings=settings, llm=llm, engine=engine, offline_dice=True)
    g = llm.guard
    assert isinstance(g, ClaudeGuard) and (g.run_budget, g.daily_budget, g.monthly_budget) == (3.0, 7.0, 50.0)
    from rpg_gm_agents.llm.factory import make_provider
    fake = LLMClient(make_provider(Settings()), Settings())
    build_services(settings=Settings(), llm=fake, engine=engine, offline_dice=True)
    assert fake.guard is None


# --- Paramètres modifiables (CA-10) -------------------------------------------------------------------------------

def test_caps_are_settings_with_the_cdc_defaults():
    base = {"LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "k", "MODEL_ROUTER": MODEL}
    s = Settings.from_env(base)
    assert (s.run_cap(), s.daily_budget, s.monthly_budget) == (2.0, 20.0, 100.0)  # Haiku : 2 $ par lancement
    sonnet = Settings.from_env({**base, "MODEL_NARRATOR": "claude-sonnet-5-5"})
    assert sonnet.run_cap() == 10.0  # Sonnet : 10 $ par lancement
    s = Settings.from_env({**base, "LLM_RUN_BUDGET": "0.5", "LLM_DAILY_BUDGET": "5", "LLM_MONTHLY_BUDGET": "40"})
    assert (s.run_cap(), s.daily_budget, s.monthly_budget) == (0.5, 5.0, 40.0)
    for bad in ("0", "-1", "nan", "x"):
        with pytest.raises(ConfigError):
            Settings.from_env({**base, "LLM_RUN_BUDGET": bad})
        with pytest.raises(ConfigError):
            Settings.from_env({**base, "LLM_DAILY_BUDGET": bad})


# --- Suivi et rapport : la bascule apparaît (CA-8) -----------------------------------------------------------------

def test_the_report_shows_the_fallbacks_of_each_test():
    engine = make_engine("sqlite://")
    wire = Wire(ok(ONE_CENT))
    llm = client(wire, engine, run_budget=0.0102, run_label="recette-haiku")
    say(llm), say(llm)
    rep = month_report(engine, current_month(), budget=100.0)
    t, = rep["tests"]
    assert t["run"] == "recette-haiku" and t["calls"] == 1
    assert t["fallbacks"] == {"run_cap": 1}
    text = render_report(rep, currency="USD")
    assert "Bascule sur le faux fournisseur" in text and "plafond du lancement" in text


def test_a_test_entirely_on_the_fake_still_appears_in_the_report():
    engine = make_engine("sqlite://")
    seed(engine, 100.0)
    llm = client(Wire(), engine, daily=1000.0, run_label="trop-tard")
    say(llm)
    tests = {t["run"]: t for t in month_report(engine, current_month(), budget=100.0)["tests"]}
    assert tests["trop-tard"]["fallbacks"] == {"month_cap": 1} and tests["trop-tard"]["calls"] == 0


# --- Alertes à 50 % et 80 % du budget mensuel (CA-9) ---------------------------------------------------------------

class Inbox:
    def __init__(self):
        self.alerts = []

    async def __call__(self, alert):
        self.alerts.append(alert)


def test_alerts_fire_once_at_50_and_80_percent_of_a_reduced_budget():
    engine = make_engine("sqlite://")
    seed(engine, 0.045)
    inbox = Inbox()
    wire = Wire(*[ok(ONE_CENT) for _ in range(5)])
    llm = client(wire, engine, monthly=0.1, notify=inbox)  # budget de test : 0,10 $
    talk(llm)  # 0,055 $ : 55 %
    assert [a["threshold"] for a in inbox.alerts] == [50]
    talk(llm, 3)  # 0,065 $, 0,075 $ puis 0,085 $ : 85 %
    talk(llm)  # déjà alerté pour 80 % : pas de doublon
    assert [a["threshold"] for a in inbox.alerts] == [50, 80]
    a = inbox.alerts[1]
    assert a["month"] == current_month() and a["budget"] == 0.1 and a["spent"] == pytest.approx(0.085)
    with Session(engine) as s:
        rows = s.exec(select(LLMBudgetAlertRow)).all()
    assert sorted((r.threshold, r.delivered) for r in rows) == [(50, True), (80, True)]


def test_an_alert_is_kept_and_retried_when_delivery_fails():
    engine = make_engine("sqlite://")
    seed(engine, 0.055)
    calls = []

    async def down(alert):
        calls.append(alert["threshold"])
        raise httpx.ConnectError("paperclip down")
    wire = Wire(ok(), ok())
    llm = client(wire, engine, monthly=0.1, notify=down)
    now = [10_000.0]
    llm.guard.clock = lambda: now[0]
    talk(llm)  # l'échec de l'alerte ne casse jamais l'appel
    now[0] += llm.guard.pause_s + 1
    inbox = Inbox()
    llm.guard.notify = inbox
    talk(llm)
    assert calls == [50] and [a["threshold"] for a in inbox.alerts] == [50]


def test_a_call_never_waits_for_paperclip():
    engine = make_engine("sqlite://")
    seed(engine, 0.055)
    started = []

    async def slow(alert):
        started.append(alert["threshold"])
        await asyncio.sleep(30)
    llm = client(Wire(ok()), engine, monthly=0.1, notify=slow)
    budget = turn()

    async def go():
        resp = await asyncio.wait_for(llm.complete("narrator", [Message("user", "u")], budget), 5)
        await asyncio.sleep(0)
        return resp
    assert run(go()).content == "réponse Claude"
    assert started == [50] and budget.session.reserved_eur == 0 and budget.session.spent_eur > 0


def test_an_undelivered_alert_of_last_month_is_still_delivered():
    engine = make_engine("sqlite://")
    with Session(engine) as s:
        s.add(LLMBudgetAlertRow(month="2026-01", threshold=80, spent=85.0, budget=100.0))
        s.commit()
    inbox = Inbox()
    talk(client(Wire(ok()), engine, notify=inbox))
    assert [(a["month"], a["threshold"]) for a in inbox.alerts] == [("2026-01", 80)]


def test_alerts_without_notifier_stay_pending_in_the_report():
    engine = make_engine("sqlite://")
    seed(engine, 0.085)
    llm = client(Wire(ok()), engine, monthly=0.1)
    say(llm)
    rep = month_report(engine, current_month(), budget=0.1)
    assert [(a["threshold"], a["delivered"]) for a in rep["alerts"]] == [(50, False), (80, False)]
    assert "Alerte 80 %" in render_report(rep, currency="USD")


def test_paperclip_notifier_posts_a_human_only_confirmation_card():
    seen = []

    def handler(request):
        seen.append((request.url.path, request.headers["authorization"], json.loads(request.content)))
        return httpx.Response(201, json={"id": "i1"})
    notify = PaperclipNotifier("https://paperclip.test/", "pc-key", "YVE-999",
                               http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    run(notify({"month": "2026-12", "threshold": 80, "spent": 81.5, "budget": 100.0, "currency": "USD"}))
    (path, auth, body), = seen
    assert path == "/api/issues/YVE-999/interactions" and auth == "Bearer pc-key"
    assert body["kind"] == "request_confirmation" and body["resolverPolicy"] == "human_only"
    assert body["idempotencyKey"] == "llm-budget-alert:2026-12:80"
    assert "80 %" in body["title"] and "81.50" in body["payload"]["prompt"]


def test_paperclip_notifier_treats_an_existing_card_as_delivered():
    notify = PaperclipNotifier("https://paperclip.test", "k", "YVE-1",
                               http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(409))))
    run(notify({"month": "2026-12", "threshold": 50, "spent": 50.0, "budget": 100.0, "currency": "USD"}))


def test_paperclip_notifier_is_configured_from_the_environment():
    from rpg_gm_agents.llm.guard import notifier_from_env
    assert notifier_from_env({}) is None
    n = notifier_from_env({"LLM_ALERT_PAPERCLIP_URL": "https://p.test", "LLM_ALERT_PAPERCLIP_KEY": "k",
                           "LLM_ALERT_PAPERCLIP_ISSUE": "YVE-1"})
    assert isinstance(n, PaperclipNotifier) and "k" not in repr(n)
    with pytest.raises(ConfigError):
        notifier_from_env({"LLM_ALERT_PAPERCLIP_URL": "https://p.test"})


def test_bench_trials_of_a_live_variant_share_one_launch_cap(tmp_path, monkeypatch):
    from rpg_gm_agents.bench import runner
    monkeypatch.setenv("GM_AGENTS_DATABASE_URL", f"sqlite:///{tmp_path}/gm.sqlite")
    monkeypatch.setattr(runner, "_GUARDS", {})
    settings = Settings(provider="anthropic", models={"narrator": MODEL}, prices={MODEL: PRICE}, run_budget=0.0102)
    wire = Wire(ok(ONE_CENT))
    first = runner._live_llm(runner.RecordingProvider(provider(wire)), settings, "bench:haiku:a#0", "haiku")
    second = runner._live_llm(runner.RecordingProvider(provider(wire)), settings, "bench:haiku:a#1", "haiku")
    assert first.guard is second.guard and first.guard.run_budget == 0.0102
    assert say(first).content == "réponse Claude"
    assert say(second).model == "fake-reactive"  # le second essai hérite du plafond atteint par le premier


def test_a_bench_trial_waits_for_the_alert_being_delivered(tmp_path, monkeypatch):
    from rpg_gm_agents.bench import runner
    engine = make_engine("sqlite://")
    seed(engine, 0.055)
    delivered = []

    async def slow(alert):
        await asyncio.sleep(0.05)
        delivered.append(alert["threshold"])
    llm = client(Wire(ok()), engine, monthly=0.1, notify=slow)

    async def trial():  # comme _play : un asyncio.run par essai, qui annulerait une remise encore en cours
        await llm.complete("narrator", [Message("user", "u")], turn())
        await runner._drain_alerts(llm)
    run(trial())
    assert delivered == [50]
