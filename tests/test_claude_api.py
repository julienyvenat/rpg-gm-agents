"""Fournisseur Claude direct (CDC Claude API, lots 0 à 2) : requêtes, cache des prompts, lots, suivi des coûts.

Aucun appel réseau : le client du SDK `anthropic` est branché sur un transport simulé. Les appels réels (Haiku) sont
dans tests/test_claude_api_real.py, ignorés sans ANTHROPIC_API_KEY.
"""
import asyncio
import json

import anthropic
import httpx2
import pytest
from pydantic import BaseModel
from sqlmodel import Session, select

from rpg_gm_agents.config import Limits, Price, Settings
from rpg_gm_agents.costs import CostLedger, month_report, render_report
from rpg_gm_agents.db import LLMCostRow, make_engine
from rpg_gm_agents.errors import InvalidModelOutput, LLMUnavailable
from rpg_gm_agents.llm.budget import SessionBudget, cost_eur
from rpg_gm_agents.llm.claude_api import ClaudeProvider
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.factory import make_provider
from rpg_gm_agents.llm.types import LLMRequest, Message, ToolCall, ToolSpec, Usage

SECRET = "sk-ant-SENTINEL-SECRET"
MODEL = "claude-haiku-5-5"
PRICE = Price(0.10, 0.50, cache_read=0.01, cache_write=0.125)


def run(coro):
    return asyncio.run(coro)


def message(content, *, stop="end_turn", usage=None):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": MODEL, "content": content,
            "stop_reason": stop, "stop_sequence": None,
            "usage": usage or {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 0,
                               "cache_creation_input_tokens": 0}}


class Wire:
    """Transport simulé : garde chaque requête (méthode, chemin, corps JSON) et rejoue des réponses."""

    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body, dict(request.headers)))
        status, payload = self.responses.pop(0)
        if isinstance(payload, str):
            return httpx2.Response(status, text=payload, headers={"content-type": "application/x-ndjson"})
        return httpx2.Response(status, json=payload)

    @property
    def bodies(self):
        return [b for m, p, b, h in self.requests if m == "POST"]


def provider(wire: Wire, **kw) -> ClaudeProvider:
    client = anthropic.AsyncAnthropic(api_key=SECRET, base_url="https://api.anthropic.test", max_retries=0,
                                      http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(wire)))
    return ClaudeProvider(SECRET, client=client, **kw)


TOOLS = [ToolSpec("get_character", "Read a character sheet", {"type": "object", "properties": {"ident": {"type": "string"}},
                                                               "required": ["ident"]})]


# --- Lot 0 : fournisseur, outils, sorties structurées ------------------------------------------------------------

def test_settings_select_anthropic_and_read_its_key_and_options():
    s = Settings.from_env({"LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": SECRET, "MODEL_ROUTER": MODEL,
                           "ANTHROPIC_EFFORT": "medium", "ANTHROPIC_THINKING": "adaptive"})
    assert s.provider == "anthropic" and s.api_key() == SECRET
    assert (s.anthropic_effort, s.anthropic_thinking) == ("medium", "adaptive")
    assert SECRET not in repr(s)
    p = make_provider(s)
    assert isinstance(p, ClaudeProvider) and p.name == "anthropic" and SECRET not in repr(p)


def test_missing_key_is_guided():
    from rpg_gm_agents.errors import ConfigError
    with pytest.raises(ConfigError) as e:
        make_provider(Settings.from_env({"LLM_PROVIDER": "anthropic"}))
    assert e.value.reason == "api_key_missing" and "ANTHROPIC_API_KEY" in str(e.value)


@pytest.mark.parametrize("env", [{"ANTHROPIC_EFFORT": "huge"}, {"ANTHROPIC_THINKING": "enabled"},
                                 {"ANTHROPIC_BATCH": "maybe"}])
def test_bad_anthropic_options_are_refused(env):
    from rpg_gm_agents.errors import ConfigError
    with pytest.raises(ConfigError):
        Settings.from_env({"LLM_PROVIDER": "anthropic", **env})


def test_plain_text_call_body_and_parse():
    wire = Wire((200, message([{"type": "text", "text": "Bonjour."}])))
    p = provider(wire, effort="low")
    resp = run(p.complete(LLMRequest(MODEL, [Message("system", "Consignes."), Message("user", "Salut")], max_tokens=300,
                                     temperature=0.2)))
    assert resp.content == "Bonjour." and resp.tool_calls == [] and resp.model == MODEL
    assert resp.usage == Usage(10, 5)
    (method, path, body, headers), = wire.requests
    assert path == "/v1/messages" and headers["authorization"] == f"Bearer {SECRET}"
    assert body["model"] == MODEL and body["max_tokens"] == 300
    assert body["messages"] == [{"role": "user", "content": "Salut"}]
    # Ni température (refusée par les modèles 5.5), ni thinking imposé par défaut ; effort explicite.
    assert "temperature" not in body and "thinking" not in body
    assert body["output_config"] == {"effort": "low"}


def test_tool_call_round_trip_keeps_ids_thinking_blocks_and_groups_results():
    wire = Wire(
        (200, message([{"type": "thinking", "thinking": "", "signature": "sig-1"},
                       {"type": "text", "text": "Je lis la fiche."},
                       {"type": "tool_use", "id": "toolu_1", "name": "get_character", "input": {"ident": "pc/a"}},
                       {"type": "tool_use", "id": "toolu_2", "name": "get_character", "input": {"ident": "pc/b"}}],
                      stop="tool_use")),
        (200, message([{"type": "text", "text": "Fini."}])))
    p = provider(wire)
    msgs = [Message("system", "Arbitre."), Message("user", "Attaque")]
    first = run(p.complete(LLMRequest(MODEL, msgs, tools=TOOLS)))
    assert [c.id for c in first.tool_calls] == ["toolu_1", "toolu_2"]
    assert first.tool_calls[0] == ToolCall("toolu_1", "get_character", {"ident": "pc/a"})
    msgs += [Message("assistant", first.content, tool_calls=first.tool_calls, provider_blocks=first.provider_blocks),
             Message("tool", '{"hp": 3}', tool_call_id="toolu_1", name="get_character"),
             Message("tool", '{"error": "x"}', tool_call_id="toolu_2", name="get_character")]
    run(p.complete(LLMRequest(MODEL, msgs, tools=TOOLS)))
    body = wire.bodies[1]
    assert body["tools"] == [{"name": "get_character", "description": "Read a character sheet",
                              "input_schema": TOOLS[0].parameters}]
    assert "tool_choice" not in body  # auto par défaut ; any/tool sont refusés par les modèles 5.5
    assistant, results = body["messages"][1], body["messages"][2]
    # Les blocs de réflexion signés repartent tels quels, avant le texte et les appels d'outils.
    assert assistant == {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "", "signature": "sig-1"}, {"type": "text", "text": "Je lis la fiche."},
        {"type": "tool_use", "id": "toolu_1", "name": "get_character", "input": {"ident": "pc/a"}},
        {"type": "tool_use", "id": "toolu_2", "name": "get_character", "input": {"ident": "pc/b"}}]}
    # Tous les résultats d'outils dans UN seul message utilisateur.
    assert results == {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": '{"hp": 3}'},
        {"type": "tool_result", "tool_use_id": "toolu_2", "content": '{"error": "x"}', "is_error": True}]}


def test_assistant_message_from_another_provider_is_rebuilt():
    wire = Wire((200, message([{"type": "text", "text": "ok"}])))
    msgs = [Message("system", "s"), Message("user", "u"),
            Message("assistant", None, tool_calls=[ToolCall("call_0", "roll", {"n": 1})]),
            Message("tool", "4", tool_call_id="call_0", name="roll"),
            Message("assistant", ""), Message("user", "Invalid output.")]
    roll = ToolSpec("roll", "Roll dice", {"type": "object", "properties": {"n": {"type": "integer"}}})
    run(provider(wire).complete(LLMRequest(MODEL, msgs, tools=[roll])))
    sent = wire.bodies[0]["messages"]
    assert sent[1] == {"role": "assistant", "content": [{"type": "tool_use", "id": "call_0", "name": "roll", "input": {"n": 1}}]}
    assert sent[2]["content"][0]["type"] == "tool_result"
    # Un texte vide est refusé par l'API : remplacé, jamais envoyé vide.
    assert sent[3] == {"role": "assistant", "content": "(empty)"}


class Intent(BaseModel):
    kind: str
    target: str | None = None


def test_structured_output_uses_output_config_format():
    wire = Wire((200, message([{"type": "text", "text": '{"kind": "action", "target": null}'}])))
    llm = LLMClient(provider(wire), Settings(provider="anthropic", models={"router": MODEL}, prices={MODEL: PRICE}))
    out = run(llm.structured("router", [Message("system", "Routeur."), Message("user", "je frappe")], Intent,
                             SessionBudget(Limits()).new_turn(), max_tokens=200))
    assert out == Intent(kind="action")
    fmt = wire.bodies[0]["output_config"]["format"]
    assert fmt["type"] == "json_schema" and fmt["schema"]["type"] == "object"
    assert fmt["schema"]["additionalProperties"] is False and set(fmt["schema"]["properties"]) == {"kind", "target"}


@pytest.mark.parametrize("status,reason", [(401, "llm_rejected"), (403, "llm_rejected"), (400, "llm_rejected"),
                                           (429, "llm_rate_limited"), (529, "llm_unavailable"), (500, "llm_unavailable")])
def test_http_errors_are_sanitized(status, reason):
    wire = Wire((status, {"type": "error", "error": {"type": "x", "message": f"bad {SECRET}"}}))
    with pytest.raises(LLMUnavailable) as e:
        run(provider(wire).complete(LLMRequest(MODEL, [Message("user", "u")])))
    assert e.value.reason == reason and SECRET not in str(e.value) and "bad" not in str(e.value)
    if status == 401:
        assert "ANTHROPIC_API_KEY" in str(e.value)


def test_network_error_is_unavailable():
    def boom(request):
        raise httpx2.ConnectError("down")
    client = anthropic.AsyncAnthropic(api_key=SECRET, base_url="https://api.anthropic.test", max_retries=0,
                                      http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(boom)))
    with pytest.raises(LLMUnavailable) as e:
        run(ClaudeProvider(SECRET, client=client).complete(LLMRequest(MODEL, [Message("user", "u")])))
    assert e.value.reason == "llm_unavailable"


def test_refusal_is_an_invalid_output_whose_usage_is_still_charged():
    wire = Wire((200, message([], stop="refusal", usage={"input_tokens": 40, "output_tokens": 0})))
    with pytest.raises(InvalidModelOutput) as e:
        run(provider(wire).complete(LLMRequest(MODEL, [Message("user", "u")])))
    assert e.value.reason == "llm_refused" and e.value.response_received
    assert e.value.response_usage == Usage(40, 0)


# --- Lot 1 : cache des prompts et traitement par lots ---------------------------------------------------------------

def test_prompt_cache_breakpoints_fixed_order_tools_system_then_conversation():
    wire = Wire((200, message([{"type": "text", "text": "ok"}])))
    run(provider(wire).complete(LLMRequest(MODEL, [Message("system", "Consignes de l'arbitre."), Message("user", "u")],
                                           tools=TOOLS)))
    body = wire.bodies[0]
    # Ordre de rendu de l'API : outils → système → messages. Le système (consignes) clôt le préfixe stable partagé entre
    # tous les appels du même agent ; le cache automatique couvre ensuite toute la conversation (boucle d'outils).
    assert body["system"] == [{"type": "text", "text": "Consignes de l'arbitre.", "cache_control": {"type": "ephemeral"}}]
    assert body["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in json.dumps(body["tools"]) + json.dumps(body["messages"])  # 2 points de cache sur 4 permis


def test_cache_usage_is_reported_and_priced():
    usage = {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 2000, "cache_creation_input_tokens": 1000}
    wire = Wire((200, message([{"type": "text", "text": "ok"}], usage=usage)))
    resp = run(provider(wire).complete(LLMRequest(MODEL, [Message("user", "u")])))
    assert resp.usage == Usage(100, 50, cache_read_tokens=2000, cache_write_tokens=1000)
    assert resp.usage.total == 3150
    # 100×0,10 + 2000×0,01 + 1000×0,125 + 50×0,50 = 180 par million
    assert cost_eur(PRICE, resp.usage) == pytest.approx(180 / 1_000_000)


def test_cache_prices_default_to_the_claude_multipliers_only_for_claude():
    p = Price(2.0, 10.0)
    assert (p.read, p.write, p.worst_input) == (2.0, 2.0, 2.0)  # autres fournisseurs : réservation inchangée
    assert p.with_claude_cache_defaults() == Price(2.0, 10.0, 0.2, 2.5)
    assert Price(2.0, 10.0, cache_read=0.1).with_claude_cache_defaults() == Price(2.0, 10.0, 0.1, 2.5)
    settings = Settings(provider="anthropic", models={"router": MODEL}, prices={MODEL: Price(2.0, 10.0)})
    assert LLMClient(provider(Wire()), settings)._price(MODEL) == Price(2.0, 10.0, 0.2, 2.5)


def test_llm_prices_accept_cache_prices():
    s = Settings.from_env({"LLM_PROVIDER": "anthropic", "LLM_PRICES": json.dumps(
        {MODEL: {"input": 0.1, "output": 0.5, "cache_read": 0.01, "cache_write": 0.125}})})
    assert s.prices[MODEL] == PRICE
    with pytest.raises(Exception):
        Settings.from_env({"LLM_PRICES": json.dumps({MODEL: {"input": 0.1, "output": 0.5, "cache_read": -1}})})


def test_reservation_covers_a_cache_write_of_the_whole_input():
    turn = SessionBudget(Limits()).new_turn()
    r = turn.reserve(PRICE, 1000, 100)
    assert r.held_eur == pytest.approx((1000 * 0.125 + 100 * 0.5) / 1_000_000)


def test_batch_mode_groups_concurrent_calls_into_one_batch_at_half_price():
    ndjson = "\n".join(json.dumps({"custom_id": cid, "result": {"type": "succeeded", "message": message(
        [{"type": "text", "text": text}], usage={"input_tokens": 10, "output_tokens": 4})}})
        for cid, text in (("r1", "deux"), ("r0", "un")))
    ended = {"id": "msgbatch_1", "type": "message_batch", "processing_status": "ended",
             "results_url": "https://api.anthropic.test/v1/messages/batches/msgbatch_1/results"}
    wire = Wire((200, {"id": "msgbatch_1", "type": "message_batch", "processing_status": "in_progress"}),
                (200, {"id": "msgbatch_1", "type": "message_batch", "processing_status": "in_progress"}),
                (200, ended), (200, ended),  # fin du suivi, puis relecture du lot par results()
                (200, ndjson))
    p = provider(wire, batch=True, batch_poll_s=0.0, batch_window_s=0.01)

    async def both():
        return await asyncio.gather(p.complete(LLMRequest(MODEL, [Message("user", "a")])),
                                    p.complete(LLMRequest(MODEL, [Message("user", "b")])))
    a, b = run(both())
    assert (a.content, b.content) == ("un", "deux")  # résultats rangés par custom_id, pas par position
    assert a.usage.batch and b.usage.batch
    create = wire.requests[0]
    assert create[1] == "/v1/messages/batches" and [r["custom_id"] for r in create[2]["requests"]] == ["r0", "r1"]
    assert "cache_control" not in create[2]["requests"][0]["params"]  # appel unique : rien à relire dans le cache
    assert cost_eur(PRICE, a.usage) == pytest.approx((10 * 0.10 + 4 * 0.50) / 2 / 1_000_000)


def test_batch_errored_result_is_unavailable():
    ndjson = json.dumps({"custom_id": "r0", "result": {"type": "errored", "error": {"type": "error", "error": {
        "type": "overloaded_error", "message": "x"}}}})
    wire = Wire((200, {"id": "b", "type": "message_batch", "processing_status": "ended",
                       "results_url": "https://api.anthropic.test/v1/messages/batches/b/results"}),
                (200, {"id": "b", "type": "message_batch", "processing_status": "ended",
                       "results_url": "https://api.anthropic.test/v1/messages/batches/b/results"}),
                (200, ndjson))
    with pytest.raises(LLMUnavailable) as e:
        run(provider(wire, batch=True, batch_poll_s=0.0, batch_window_s=0.0).complete(
            LLMRequest(MODEL, [Message("user", "a")])))
    assert e.value.reason == "llm_batch_failed"


def test_batch_mode_is_only_enabled_where_allowed():
    s = Settings.from_env({"LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": SECRET, "ANTHROPIC_BATCH": "on"})
    assert s.anthropic_batch is True
    assert make_provider(s).batch is False  # service de jeu : réponses en direct, jamais par lots
    assert make_provider(s, allow_batch=True).batch is True  # banc d'évaluation


# --- Lot 2 : suivi des coûts par test et par agent -------------------------------------------------------------------

def _client_with_ledger(wire, engine, run_label="recette-1"):
    settings = Settings(provider="anthropic", models={"router": MODEL, "narrator": MODEL}, prices={MODEL: PRICE})
    llm = LLMClient(provider(wire), settings)
    llm.on_call = CostLedger(engine, run_label)
    return llm


def test_each_call_is_recorded_with_model_agent_tokens_cache_and_cost():
    engine = make_engine("sqlite://")
    usage = {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 2000, "cache_creation_input_tokens": 1000}
    wire = Wire((200, message([{"type": "text", "text": "ok"}], usage=usage)))
    llm = _client_with_ledger(wire, engine)
    run(llm.complete("narrator", [Message("system", "s"), Message("user", "u")], SessionBudget(Limits()).new_turn()))
    with Session(engine) as s:
        row, = s.exec(select(LLMCostRow)).all()
    assert (row.run, row.provider, row.model, row.role) == ("recette-1", "anthropic", MODEL, "narrator")
    assert (row.input_tokens, row.output_tokens, row.cache_read_tokens, row.cache_write_tokens) == (100, 50, 2000, 1000)
    assert row.cost == pytest.approx(180 / 1_000_000) and row.batch is False and row.failed is False


def test_a_billed_failed_call_is_recorded_too():
    engine = make_engine("sqlite://")
    wire = Wire((200, message([], stop="refusal", usage={"input_tokens": 40, "output_tokens": 0})))
    llm = _client_with_ledger(wire, engine)
    with pytest.raises(InvalidModelOutput):
        run(llm.complete("router", [Message("user", "u")], SessionBudget(Limits()).new_turn()))
    with Session(engine) as s:
        row, = s.exec(select(LLMCostRow)).all()
    assert row.failed is True and row.input_tokens == 40


def test_a_broken_ledger_never_breaks_the_turn():
    wire = Wire((200, message([{"type": "text", "text": "ok"}])))
    llm = LLMClient(provider(wire), Settings(provider="anthropic", models={"router": MODEL}, prices={MODEL: PRICE}))

    def broken(record):
        raise RuntimeError("db down")
    llm.on_call = broken
    resp = run(llm.complete("router", [Message("user", "u")], SessionBudget(Limits()).new_turn()))
    assert resp.content == "ok"


def _row(run_label, role, cost, *, provider="anthropic", when="2026-12-01T10:00:00", cache=0):
    from datetime import datetime, timezone
    return LLMCostRow(run=run_label, provider=provider, model=MODEL, role=role, input_tokens=100, output_tokens=10,
                      cache_read_tokens=cache, cache_write_tokens=0, cost=cost,
                      created_at=datetime.fromisoformat(when).replace(tzinfo=timezone.utc))


def test_month_report_by_test_and_agent_with_budget_left():
    engine = make_engine("sqlite://")
    with Session(engine) as s:
        s.add_all([_row("haiku-1", "router", 0.25, cache=500), _row("haiku-1", "narrator", 1.0),
                   _row("haiku-1", "narrator", 0.5), _row("sonnet-1", "arbiter", 30.0),
                   _row("old", "narrator", 99.0, when="2026-11-30T23:59:00"),
                   _row("openrouter", "narrator", 5.0, provider="openrouter")])
        s.commit()
    rep = month_report(engine, "2026-12", budget=100.0)
    tests = {t["run"]: t for t in rep["tests"]}
    assert set(tests) == {"haiku-1", "sonnet-1", "openrouter"}
    narr = next(a for a in tests["haiku-1"]["agents"] if a["role"] == "narrator")
    assert (narr["calls"], narr["input_tokens"], narr["cost"]) == (2, 200, 1.5)
    assert tests["haiku-1"]["cache_read_tokens"] == 500 and tests["haiku-1"]["cost"] == 1.75
    # Le budget mensuel est celui du crédit Claude API : seules les lignes du fournisseur anthropic du mois comptent.
    assert rep["claude_month_cost"] == pytest.approx(31.75) and rep["budget_left"] == pytest.approx(68.25)
    text = render_report(rep, currency="USD")
    assert "haiku-1" in text and "narrator" in text and "Reste du budget" in text and "68.25" in text


def test_costs_cli_prints_the_month_table(tmp_path, monkeypatch, capsys):
    from rpg_gm_agents.cli import main
    url = f"sqlite:///{tmp_path}/gm.sqlite"
    engine = make_engine(url)
    with Session(engine) as s:
        s.add(_row("haiku-1", "router", 0.25))
        s.commit()
    monkeypatch.setenv("GM_AGENTS_DATABASE_URL", url)
    monkeypatch.setenv("LLM_MONTHLY_BUDGET", "100")
    monkeypatch.setenv("LLM_COST_CURRENCY", "USD")
    assert main(["costs", "--month", "2026-12"]) == 0
    out = capsys.readouterr().out
    assert "haiku-1" in out and "99.75" in out and "USD" in out


def test_services_record_real_provider_calls_but_never_fake_ones(monkeypatch):
    from rpg_gm_agents.services import build_services
    engine = make_engine("sqlite://")
    wire = Wire((200, message([{"type": "text", "text": "ok"}])))
    settings = Settings(provider="anthropic", models={"router": MODEL}, prices={MODEL: PRICE}, cost_run="recette-2")
    llm = LLMClient(provider(wire), settings)
    build_services(settings=settings, llm=llm, engine=engine, offline_dice=True)
    assert isinstance(llm.on_call, CostLedger) and llm.on_call.run == "recette-2"
    fake = LLMClient(make_provider(Settings()), Settings())
    build_services(settings=Settings(), llm=fake, engine=engine, offline_dice=True)
    assert fake.on_call is None


def test_bench_live_batch_variant_skips_latency_and_labels_each_trial(tmp_path, monkeypatch):
    from rpg_gm_agents.bench import runner
    from rpg_gm_agents.bench.scenarios import SCENARIOS
    sc = SCENARIOS[0]
    live = runner.Variant("haiku-lots", mode="live", env={"LLM_PROVIDER": "anthropic", "ANTHROPIC_BATCH": "on"},
                          limits={"max_latency_ms": 1000, "max_eur": 0.5})
    assert runner.batch_mode(live) and not runner.batch_mode(runner.Variant("fake-gold"))
    assert runner._limits(sc, live) == {"max_eur": 0.5}
    monkeypatch.setenv("GM_AGENTS_DATABASE_URL", f"sqlite:///{tmp_path}/gm.sqlite")
    wire = Wire((200, message([{"type": "text", "text": "ok"}])))
    llm = runner._live_llm(runner.RecordingProvider(provider(wire)),
                           Settings(provider="anthropic", models={"router": MODEL}, prices={MODEL: PRICE}), "bench:haiku:x#0")
    run(llm.complete("router", [Message("user", "u")], SessionBudget(Limits()).new_turn()))
    rep = month_report(make_engine(), datetime_month(), budget=100.0)
    assert [t["run"] for t in rep["tests"]] == ["bench:haiku:x#0"]


def datetime_month():
    from rpg_gm_agents.costs import current_month
    return current_month()


# --- Revue indépendante de la PR #32 ---------------------------------------------------------------------------------

def test_tool_history_without_tools_is_flattened_to_text():
    """Relance structurée de l'arbitre après sa boucle d'outils : l'API refuse tool_use/tool_result sans `tools`."""
    wire = Wire((200, message([{"type": "text", "text": "{}"}])))
    msgs = [Message("system", "s"), Message("user", "u"),
            Message("assistant", "Je lis.", tool_calls=[ToolCall("toolu_1", "get_character", {"ident": "pc/a"})],
                    provider_blocks=[{"type": "thinking", "thinking": "", "signature": "sig"},
                                     {"type": "tool_use", "id": "toolu_1", "name": "get_character", "input": {"ident": "pc/a"}}]),
            Message("tool", '{"hp": 3}', tool_call_id="toolu_1", name="get_character"),
            Message("assistant", "Il a 3 PV."), Message("user", "Now output your final resolution as JSON.")]
    run(provider(wire).complete(LLMRequest(MODEL, msgs, response_schema=Intent.model_json_schema())))
    body = wire.bodies[0]
    sent = json.dumps(body["messages"])
    assert "tools" not in body and "tool_use" not in sent and "tool_result" not in sent and "thinking" not in sent
    assert body["messages"][1] == {"role": "assistant", "content": 'Je lis.\n[tool call get_character {"ident": "pc/a"}]'}
    assert body["messages"][2] == {"role": "user", "content": '[tool result get_character] {"hp": 3}'}


def test_batch_call_arriving_while_a_batch_is_polled_is_sent_in_the_next_batch():
    def ended(i):
        return {"id": f"b{i}", "type": "message_batch", "processing_status": "ended",
                "results_url": f"https://api.anthropic.test/v1/messages/batches/b{i}/results"}

    def result(text):
        return json.dumps({"custom_id": "r0", "result": {"type": "succeeded", "message": message(
            [{"type": "text", "text": text}])}})
    wire = Wire((200, {"id": "b1", "type": "message_batch", "processing_status": "in_progress"}),
                (200, ended(1)), (200, ended(1)), (200, result("A")),
                (200, ended(2)), (200, ended(2)), (200, result("B")))
    p = provider(wire, batch=True, batch_poll_s=0.05, batch_window_s=0.0)

    async def late():
        a = asyncio.create_task(p.complete(LLMRequest(MODEL, [Message("user", "a")])))
        await asyncio.sleep(0.02)  # pendant le suivi du premier lot
        b = await asyncio.wait_for(p.complete(LLMRequest(MODEL, [Message("user", "b")])), 2)
        return (await a).content, b.content
    assert run(late()) == ("A", "B")


def test_a_cancelled_call_is_recorded_with_its_charged_estimate():
    engine = make_engine("sqlite://")

    class Hang:
        name = "anthropic"

        async def complete(self, request):
            await asyncio.sleep(10)
    llm = LLMClient(Hang(), Settings(provider="anthropic", models={"router": MODEL}, prices={MODEL: PRICE}))
    llm.on_call = CostLedger(engine, "t")
    turn = SessionBudget(Limits()).new_turn()

    async def cancel():
        task = asyncio.create_task(llm.complete("router", [Message("user", "u" * 300)], turn))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run(cancel())
    with Session(engine) as s:
        row, = s.exec(select(LLMCostRow)).all()
    assert row.failed and row.input_tokens > 0 and row.cost == pytest.approx(turn.eur)


def test_batch_mode_needs_the_claude_provider(monkeypatch):
    from rpg_gm_agents.bench import runner
    monkeypatch.setenv("ANTHROPIC_BATCH", "on")
    assert not runner.batch_mode(runner.Variant("or", mode="live", env={"LLM_PROVIDER": "openrouter"}))
    assert runner.batch_mode(runner.Variant("c", mode="live", env={"LLM_PROVIDER": "anthropic"}))


def test_explicit_zero_cache_prices_stay_free():
    env = {"LLM_PROVIDER": "openrouter", "GM_AGENTS_FREE_ONLY": "true", "MODEL_ROUTER": "a/b:free",
           "MODEL_ARBITER": "a/b:free", "MODEL_NARRATOR": "a/b:free", "MODEL_DIRECTOR": "a/b:free",
           "MODEL_ARCHITECT": "a/b:free",
           "LLM_PRICES": json.dumps({"a/b:free": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}})}
    assert Settings.from_env(env).free_only


# --- Revue indépendante de la PR #32, second passage ----------------------------------------------------------------

def test_single_shot_call_writes_only_the_stable_prefix_to_the_cache():
    wire = Wire((200, message([{"type": "text", "text": "ok"}])))
    run(provider(wire).complete(LLMRequest(MODEL, [Message("system", "Consignes du routeur."), Message("user", "u")])))
    body = wire.bodies[0]
    # Sans outils, la conversation n'est jamais renvoyée : l'écrire au cache coûterait 1,25 fois l'entrée pour rien.
    assert "cache_control" not in body
    assert body["system"][-1]["cache_control"] == {"type": "ephemeral"}


def test_stable_context_prefix_gets_its_own_breakpoint():
    wire = Wire((200, message([{"type": "text", "text": "ok"}])))
    text = "SCENE stable\n\nPLAYER volatile"
    run(provider(wire).complete(LLMRequest(MODEL, [Message("system", "s"), Message("user", text, cache_split=12)],
                                           tools=TOOLS)))
    body = wire.bodies[0]
    assert body["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "SCENE stable", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "\n\nPLAYER volatile"}]}]
    assert json.dumps(body).count("cache_control") == 3  # système, contexte stable, conversation : 3 points sur 4


def test_narrator_puts_recap_and_summary_before_the_volatile_context():
    from types import SimpleNamespace

    from rpg_gm_agents.agents.narrator import Narrator, NarrationRequest
    mem = SimpleNamespace(summary="Résumé.", lines=["a: b"])

    def blocks(scene):
        req = NarrationRequest("Elarion", "Je salue.", scene_context=scene, lore_context="Lore du tour.", previously="Recap.")
        text, split = Narrator._context_block(req, mem)
        return text[:split], text[split:]
    stable, volatile = blocks("Combat, round 2.")
    assert "Recap." in stable and "Résumé." in stable
    assert all(x in volatile for x in ("Combat, round 2.", "Lore du tour.", "a: b", "Je salue."))
    assert blocks("Combat, round 3.")[0] == blocks("")[0] == stable  # la scène change à chaque round : hors du cache
    assert Narrator._context_block(NarrationRequest("E", "x"), SimpleNamespace(summary="", lines=[]))[1] is None


def test_claude_costs_default_to_dollars():
    assert Settings.from_env({"LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": SECRET}).cost_currency == "USD"
    assert Settings.from_env({"LLM_PROVIDER": "fake"}).cost_currency == "EUR"
    assert Settings.from_env({"LLM_PROVIDER": "anthropic", "LLM_COST_CURRENCY": "EUR"}).cost_currency == "EUR"


def test_a_timed_out_batch_reports_the_requests_already_billed(monkeypatch):
    from rpg_gm_agents.llm import claude_api
    logged = []
    monkeypatch.setattr(claude_api, "log_event", lambda event, level=None, **f: logged.append((event, f)))
    batch = {"id": "b", "type": "message_batch", "processing_status": "in_progress"}
    cancelled = {**batch, "processing_status": "canceling",
                 "request_counts": {"processing": 0, "succeeded": 2, "errored": 0, "canceled": 1, "expired": 0}}
    wire = Wire((200, batch), (200, cancelled))
    with pytest.raises(LLMUnavailable):
        run(provider(wire, batch=True, batch_poll_s=0.0, batch_window_s=0.0, batch_max_wait_s=-1).complete(
            LLMRequest(MODEL, [Message("user", "a")])))
    assert logged == [("llm.batch_cancelled", {"rows": 2, "reason": "llm_batch_failed"})]
