import asyncio
import json

import httpx
import pytest
from pydantic import BaseModel

from rpg_gm_agents.config import Limits, Price, Settings
from rpg_gm_agents.errors import BudgetExceeded, ConfigError, InvalidModelOutput, LLMUnavailable
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.factory import make_client, make_provider
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.gemini import GeminiProvider
from rpg_gm_agents.llm.openai_compat import OpenAICompatProvider
from rpg_gm_agents.llm.schema import gemini_schema, strict_schema
from rpg_gm_agents.llm.types import LLMRequest, Message, ToolSpec

SECRET = "sk-SENTINEL-SECRET"


def run(coro):
    return asyncio.run(coro)


class Intent(BaseModel):
    intent: str
    target: str | None = None


class Wrapper(BaseModel):
    inner: Intent
    items: list[Intent] = []


def mock_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ---------- config ----------
def test_settings_defaults_and_models():
    s = Settings.from_env({"MODEL_ARBITER": "gpt-x", "LLM_PROVIDER": "openai", "OPENAI_API_KEY": SECRET})
    assert s.model_for("arbiter") == "gpt-x"
    with pytest.raises(ConfigError):
        s.model_for("narrator")  # MODEL_NARRATOR absent
    with pytest.raises(ConfigError):
        s.model_for("wizard")
    assert SECRET not in repr(s)


def test_settings_validation():
    with pytest.raises(ConfigError):
        Settings.from_env({"LLM_PROVIDER": "bogus"})
    with pytest.raises(ConfigError):
        Settings.from_env({"LLM_PROVIDER": "fake", "GM_AGENTS_ENV": "production"})
    with pytest.raises(ConfigError):
        Settings.from_env({"LLM_PRICES": "not json"})
    with pytest.raises(ConfigError):
        Settings.from_env({"MAX_TOKENS_PER_TURN": "-1"})
    s = Settings.from_env({"LLM_PRICES": json.dumps({"m": {"input": 1, "output": 2}}), "MAX_COST_EUR_PER_TURN": "0.5"})
    assert s.prices["m"] == Price(1.0, 2.0) and s.limits.max_eur_per_turn == 0.5


def test_missing_api_key():
    with pytest.raises(ConfigError):
        make_provider(Settings.from_env({"LLM_PROVIDER": "gemini"}))


# ---------- fournisseur factice + passerelle ----------
def fake_client(script, **limits):
    s = Settings(provider="fake", limits=Limits(**limits) if limits else Limits())
    return LLMClient(FakeProvider(script), s), SessionBudget(s.limits)


def test_fake_structured_ok_and_retry():
    c, sb = fake_client(["not json", {"intent": "action", "target": "gobelin"}])
    out = run(c.structured("router", [Message("user", "hi")], Intent, sb.new_turn()))
    assert out == Intent(intent="action", target="gobelin")
    # la relance contient le rappel du schéma
    assert "Invalid output" in c.provider.requests[1].messages[-1].content
    assert c.provider.requests[0].response_schema["properties"]["intent"]


def test_structured_gives_up():
    c, sb = fake_client(["x", "y"])
    with pytest.raises(InvalidModelOutput):
        run(c.structured("router", [Message("user", "hi")], Intent, sb.new_turn()))


def test_fake_script_exhausted_and_exception():
    c, sb = fake_client([LLMUnavailable()])
    with pytest.raises(LLMUnavailable):
        run(c.complete("router", [Message("user", "a")], sb.new_turn()))
    with pytest.raises(LLMUnavailable):
        run(c.complete("router", [Message("user", "a")], sb.new_turn()))  # script épuisé


def test_tool_loop():
    c, sb = fake_client([{"tool": "roll_dice", "arguments": {"expression": "1d20"}}, "Fini"])
    seen = []

    async def execute(name, args):
        seen.append((name, args))
        return '{"total": 12}'

    tools = [ToolSpec("roll_dice", "d", {"type": "object", "properties": {}})]
    resp, msgs = run(c.run_tools("arbiter", [Message("user", "go")], tools, execute, sb.new_turn()))
    assert resp.content == "Fini" and seen == [("roll_dice", {"expression": "1d20"})]
    assert [m.role for m in msgs] == ["user", "assistant", "tool"]
    assert c.provider.requests[1].messages[-1].content == '{"total": 12}'


def test_tool_error_is_sanitized_and_loop_bounded():
    c, sb = fake_client([{"tool": "t", "arguments": {}}] * 3)

    async def boom(name, args):
        raise RuntimeError(f"secret {SECRET}")

    with pytest.raises(InvalidModelOutput):
        run(c.run_tools("arbiter", [Message("user", "go")], [ToolSpec("t", "d", {"type": "object"})], boom, sb.new_turn(),
                        max_rounds=3))
    tool_msgs = [m for r in c.provider.requests for m in r.messages if m.role == "tool"]
    assert tool_msgs and all(SECRET not in (m.content or "") for m in tool_msgs)


# ---------- budgets ----------
def priced_client(script, price=Price(1.0, 1.0), **limits):
    s = Settings(provider="openai", models={"arbiter": "m"}, prices={"m": price}, limits=Limits(**limits))
    # fournisseur factice, mais la passerelle applique les prix du modèle (provider.name != fake)
    p = FakeProvider(script)
    p.name = "scripted"
    return LLMClient(p, s), SessionBudget(s.limits)


def test_unknown_price_refused():
    s = Settings(provider="openai", models={"arbiter": "unpriced"})
    p = FakeProvider(["x"]); p.name = "scripted"
    c, sb = LLMClient(p, s), SessionBudget(s.limits)
    with pytest.raises(BudgetExceeded) as e:
        run(c.complete("arbiter", [Message("user", "a")], sb.new_turn()))
    assert e.value.reason == "unknown_price" and not p.requests


def test_turn_token_cap_reduces_max_tokens_then_blocks():
    c, sb = priced_client(["a", "b"], max_tokens_per_turn=100, max_tokens_per_session=1000)
    turn = sb.new_turn()
    run(c.complete("arbiter", [Message("user", "x" * 40)], turn, max_tokens=500))
    assert c.provider.requests[0].max_tokens <= 90  # 100 - ~10 jetons d'entrée
    assert turn.tokens == 20  # usage factice : 10 entrée estimée + 10 sortie
    with pytest.raises(BudgetExceeded):
        run(c.complete("arbiter", [Message("user", "x" * 400)], turn, max_tokens=500))
    assert len(c.provider.requests) == 1  # le second appel n'a jamais quitté le service


def test_session_cap_persists_across_turns_and_cost_cap():
    c, sb = priced_client(["a", "b", "c"], price=Price(1000.0, 1000.0), max_tokens_per_session=10_000,
                          max_eur_per_session=0.05, max_eur_per_turn=0.05)
    run(c.complete("arbiter", [Message("user", "x" * 40)], sb.new_turn(), max_tokens=20))
    assert sb.spent_eur == pytest.approx(0.02)
    run(c.complete("arbiter", [Message("user", "x" * 40)], sb.new_turn(), max_tokens=20))
    with pytest.raises(BudgetExceeded):  # 0,04 dépensés ; il ne reste pas de quoi payer l'entrée + 1 jeton
        run(c.complete("arbiter", [Message("user", "x" * 400)], sb.new_turn(), max_tokens=20))


def test_budget_error_names_the_binding_cap_scope_and_unit():
    """10b : l'erreur dit quel plafond a sauté (tour/session, jetons/euros) ; les montants sont des attributs, pas du message."""
    def hit(**kw):
        price = kw.pop("price", Price(0.0, 0.0))
        c, sb = priced_client(["a"] * 8, price=price, **kw)
        turn = sb.new_turn()
        with pytest.raises(BudgetExceeded) as e:
            for _ in range(8):
                run(c.complete("arbiter", [Message("user", "x" * 40)], turn, max_tokens=20))
        return e.value

    e = hit(max_tokens_per_turn=60, max_tokens_per_session=10_000)
    assert (e.scope, e.unit) == ("turn", "tokens") and e.message == "Turn token budget exhausted"
    assert e.details == [{"code": "budget_exceeded", "scope": "turn", "unit": "tokens"}] and e.limit == 60
    e = hit(max_tokens_per_turn=10_000, max_tokens_per_session=60)
    assert (e.scope, e.unit) == ("session", "tokens") and "60" not in e.message
    e = hit(price=Price(1000.0, 1000.0), max_tokens_per_turn=10_000, max_tokens_per_session=10_000,
            max_eur_per_turn=0.03, max_eur_per_session=5.0)
    assert (e.scope, e.unit) == ("turn", "eur") and e.message == "Turn cost budget exhausted"
    e = hit(price=Price(1000.0, 1000.0), max_tokens_per_turn=10_000, max_tokens_per_session=10_000,
            max_eur_per_turn=5.0, max_eur_per_session=0.03)
    assert (e.scope, e.unit) == ("session", "eur") and e.message == "Session cost budget exhausted"


# ---------- OpenAI / OpenRouter ----------
def test_openai_request_and_parse():
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"model": "gpt-x", "usage": {"prompt_tokens": 7, "completion_tokens": 3},
                                         "choices": [{"message": {"content": None, "tool_calls": [
                                             {"id": "c1", "type": "function",
                                              "function": {"name": "roll_dice", "arguments": "{\"expression\": \"2d6\"}"}}]}}]})

    p = OpenAICompatProvider("openai", SECRET, client=mock_client(handler))
    req = LLMRequest("gpt-x", [Message("system", "s"), Message("user", "u"),
                               Message("assistant", None, tool_calls=[]),
                               ], tools=[ToolSpec("roll_dice", "d", {"type": "object", "properties": {}})],
                     response_schema=Wrapper.model_json_schema(), max_tokens=50)
    resp = run(p.complete(req))
    assert seen["url"] == "https://api.openai.com/v1/chat/completions" and seen["auth"] == f"Bearer {SECRET}"
    assert seen["body"]["max_completion_tokens"] == 50 and "max_tokens" not in seen["body"]
    rf = seen["body"]["response_format"]["json_schema"]
    assert rf["strict"] and "$defs" not in json.dumps(rf) and rf["schema"]["additionalProperties"] is False
    assert resp.tool_calls[0].arguments == {"expression": "2d6"} and resp.usage.total == 10


def test_openrouter_uses_max_tokens_and_base_url():
    seen = {}

    def handler(request):
        seen["url"], seen["body"] = str(request.url), json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    p = OpenAICompatProvider("openrouter", SECRET, client=mock_client(handler))
    run(p.complete(LLMRequest("a/b", [Message("user", "u")], max_tokens=9)))
    assert seen["url"].startswith("https://openrouter.ai/api/v1/") and seen["body"]["max_tokens"] == 9


@pytest.mark.parametrize("status,reason", [(429, "llm_rate_limited"), (503, "llm_unavailable"), (401, "llm_rejected")])
def test_openai_http_errors_are_sanitized(status, reason):
    p = OpenAICompatProvider("openai", SECRET, client=mock_client(
        lambda r: httpx.Response(status, text=f"bad key {SECRET} and prompt text")))
    with pytest.raises(LLMUnavailable) as e:
        run(p.complete(LLMRequest("m", [Message("user", "u")])))
    assert e.value.reason == reason and SECRET not in str(e.value) and "prompt" not in str(e.value)


def test_openai_network_error_and_garbage():
    def boom(request):
        raise httpx.ConnectError(f"cannot reach {SECRET}")

    p = OpenAICompatProvider("openai", SECRET, client=mock_client(boom))
    with pytest.raises(LLMUnavailable) as e:
        run(p.complete(LLMRequest("m", [Message("user", "u")])))
    assert SECRET not in str(e.value) and e.value.__cause__ is None
    p = OpenAICompatProvider("openai", SECRET, client=mock_client(lambda r: httpx.Response(200, json={"x": 1})))
    with pytest.raises(InvalidModelOutput):
        run(p.complete(LLMRequest("m", [Message("user", "u")])))


# ---------- Gemini ----------
def test_gemini_request_and_parse():
    seen = {}

    def handler(request: httpx.Request):
        seen["url"], seen["key"], seen["body"] = str(request.url), request.headers["x-goog-api-key"], json.loads(request.content)
        return httpx.Response(200, json={"usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2},
                                         "candidates": [{"content": {"parts": [
                                             {"functionCall": {"name": "roll_dice", "args": {"expression": "1d20"}}}]}}]})

    p = GeminiProvider(SECRET, client=mock_client(handler))
    msgs = [Message("system", "sys"), Message("user", "u"),
            Message("assistant", None, tool_calls=[__import__("rpg_gm_agents.llm.types", fromlist=["ToolCall"]).ToolCall("c", "roll_dice", {"expression": "1d20"})]),
            Message("tool", '{"total": 3}', tool_call_id="c", name="roll_dice"),
            Message("tool", "plain", tool_call_id="d", name="other")]
    resp = run(p.complete(LLMRequest("gemini-x", msgs, response_schema=Wrapper.model_json_schema(), max_tokens=33)))
    assert SECRET not in seen["url"] and seen["key"] == SECRET and seen["url"].endswith("gemini-x:generateContent")
    b = seen["body"]
    assert b["systemInstruction"]["parts"][0]["text"] == "sys" and b["generationConfig"]["maxOutputTokens"] == 33
    assert [c["role"] for c in b["contents"]] == ["user", "model", "user"]
    assert len(b["contents"][2]["parts"]) == 2  # deux résultats d'outil regroupés
    assert b["contents"][2]["parts"][1]["functionResponse"]["response"] == {"result": "plain"}
    assert "$ref" not in json.dumps(b["generationConfig"]["responseSchema"])
    assert resp.tool_calls[0].name == "roll_dice" and resp.usage.total == 7


def test_gemini_errors():
    p = GeminiProvider(SECRET, client=mock_client(lambda r: httpx.Response(500, text=SECRET)))
    with pytest.raises(LLMUnavailable) as e:
        run(p.complete(LLMRequest("m", [Message("user", "u")])))
    assert SECRET not in str(e.value)
    p = GeminiProvider(SECRET, client=mock_client(lambda r: httpx.Response(200, json={"candidates": []})))
    with pytest.raises(InvalidModelOutput):
        run(p.complete(LLMRequest("m", [Message("user", "u")])))


# ---------- schémas ----------
def test_schema_helpers():
    s = strict_schema(Wrapper.model_json_schema())
    assert s["required"] == ["inner", "items"] and s["properties"]["inner"]["additionalProperties"] is False
    g = gemini_schema(Wrapper.model_json_schema())
    dumped = json.dumps(g)
    assert "$ref" not in dumped and "anyOf" not in dumped and "title" not in dumped
    assert g["properties"]["inner"]["properties"]["target"]["nullable"] is True
    with pytest.raises(ValueError):
        strict_schema({"$ref": "#/$defs/Missing", "$defs": {}})


def test_make_client_fake_default():
    c = make_client(Settings.from_env({}))
    assert c.provider.name == "fake"


# ---------- non-régression de la revue 02 ----------
from typing import Dict, Literal  # noqa: E402

from rpg_gm_agents.llm.types import LLMResponse, Usage  # noqa: E402


def test_concurrent_calls_cannot_exceed_turn_cap():
    c, sb = priced_client(["x"] * 5, max_tokens_per_turn=1500, max_tokens_per_session=10_000)
    turn = sb.new_turn()

    async def many():
        return await asyncio.gather(*[c.complete("arbiter", [Message("user", "hi")], turn, max_tokens=1000)
                                      for _ in range(5)], return_exceptions=True)

    results = run(many())
    ok = [r for r in results if not isinstance(r, Exception)]
    refused = [r for r in results if isinstance(r, BudgetExceeded)]
    assert len(ok) + len(refused) == 5 and len(refused) >= 3
    # le pire cas cumulé des appels partis ne dépasse jamais le plafond du tour
    assert sum(r.max_tokens + 1 for r in c.provider.requests) <= 1500 + len(c.provider.requests)
    assert turn.reserved_tokens == 0 and sb.reserved_tokens == 0  # tout est libéré ensuite


def test_concurrent_turns_share_session_cap():
    c, sb = priced_client(["x"] * 4, max_tokens_per_turn=1000, max_tokens_per_session=1500)

    async def many():
        return await asyncio.gather(*[c.complete("arbiter", [Message("user", "hi")], sb.new_turn(), max_tokens=1000)
                                      for _ in range(4)], return_exceptions=True)

    results = run(many())
    assert sum(not isinstance(r, Exception) for r in results) <= 2
    assert sb.spent_tokens + sb.reserved_tokens <= 1500 + 30


def test_missing_usage_is_charged_worst_case():
    c, sb = priced_client([LLMResponse(content="x", usage=None)] * 3, max_tokens_per_turn=500)
    turn = sb.new_turn()
    run(c.complete("arbiter", [Message("user", "hi")], turn, max_tokens=300))
    assert turn.tokens >= 300  # jamais zéro
    with pytest.raises(BudgetExceeded):
        run(c.complete("arbiter", [Message("user", "hi")], turn, max_tokens=300))
    c2, sb2 = priced_client([LLMResponse(content="x", usage=Usage(0, 0))])
    run(c2.complete("arbiter", [Message("user", "hi")], sb2.new_turn(), max_tokens=100))
    assert sb2.spent_tokens > 0


def test_big_tool_definitions_count_as_input():
    c, sb = priced_client(["x"], max_tokens_per_turn=1500)
    huge = ToolSpec("t", "d" * 40_000, {"type": "object", "properties": {}})
    with pytest.raises(BudgetExceeded):
        run(c.complete("arbiter", [Message("user", "hi")], sb.new_turn(), tools=[huge], max_tokens=100))
    assert not c.provider.requests


def test_overrun_after_call_raises():
    c, sb = priced_client([LLMResponse(content="x", usage=Usage(10, 5000))], max_tokens_per_turn=1000)
    with pytest.raises(BudgetExceeded):
        run(c.complete("arbiter", [Message("user", "hi")], sb.new_turn(), max_tokens=100))


def test_failed_call_releases_reservation():
    c, sb = priced_client([LLMUnavailable()], max_tokens_per_turn=1000)
    turn = sb.new_turn()
    with pytest.raises(LLMUnavailable):
        run(c.complete("arbiter", [Message("user", "hi")], turn, max_tokens=500))
    assert turn.reserved_tokens == 0 and sb.reserved_tokens == 0 and turn.tokens == 0


def test_gemini_thought_tokens_are_counted():
    p = GeminiProvider(SECRET, client=mock_client(lambda r: httpx.Response(200, json={
        "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2, "thoughtsTokenCount": 100},
        "candidates": [{"content": {"parts": [{"text": "x"}]}}]})))
    resp = run(p.complete(LLMRequest("m", [Message("user", "u")])))
    assert resp.usage.output_tokens == 102


class WithDefaultProp(BaseModel):
    default: str = "x"
    title: str = "t"
    properties: str = "p"


def test_strict_schema_keeps_properties_named_like_keywords():
    s = strict_schema(WithDefaultProp.model_json_schema())
    assert set(s["properties"]) == {"default", "title", "properties"}
    assert s["required"] == ["default", "title", "properties"]


class FreeForm(BaseModel):
    data: Dict[str, int]


class Lit(BaseModel):
    kind: Literal["a"]


def test_free_form_dict_rejected_and_const_becomes_enum():
    with pytest.raises(ValueError):
        strict_schema(FreeForm.model_json_schema())
    assert strict_schema(Lit.model_json_schema())["properties"]["kind"]["enum"] == ["a"]
    assert gemini_schema(Lit.model_json_schema())["properties"]["kind"]["enum"] == ["a"]


def test_openai_reasoning_models_get_no_temperature():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    p = OpenAICompatProvider("openai", SECRET, client=mock_client(handler))
    run(p.complete(LLMRequest("gpt-5-mini", [Message("user", "u")])))
    run(p.complete(LLMRequest("gpt-4.1", [Message("user", "u")])))
    assert "temperature" not in seen[0] and seen[1]["temperature"] == 0.2


def test_provider_repr_hides_key():
    assert SECRET not in repr(GeminiProvider(SECRET)) and SECRET not in repr(OpenAICompatProvider("openai", SECRET))


def test_run_tools_does_not_re_execute_an_identical_call_and_says_so():
    import asyncio

    from rpg_gm_agents.llm.client import LLMClient
    from rpg_gm_agents.llm.fake import FakeProvider
    from rpg_gm_agents.llm.types import Message, ToolSpec
    from rpg_gm_agents.config import Settings
    from rpg_gm_agents.llm.budget import SessionBudget
    from rpg_gm_agents.config import Limits

    call = {"tool_calls": [{"tool": "lookup", "arguments": {"q": "x"}}]}
    client = LLMClient(FakeProvider([call, call, "done"]), Settings())
    ran = []

    async def execute(name, args):
        ran.append(name)
        return '{"ok": true}'

    budget = SessionBudget(Limits()).open_turn()
    resp, msgs = asyncio.run(client.run_tools("arbiter", [Message("user", "hi")], [ToolSpec("lookup", "d", {"type": "object"})],
                                              execute, budget))
    assert ran == ["lookup"] and resp.content == "done"
    assert any(m.role == "tool" and "repeated_call" in (m.content or "") for m in msgs)


def test_run_tools_never_executes_a_tool_that_is_not_offered_and_the_loop_continues():
    c, sb = fake_client([{"tool": "invented", "arguments": {"x": 1}}, {"tool": "lookup", "arguments": {}}, "fin"])
    ran = []

    async def execute(name, args):
        ran.append(name)
        return '{"ok": true}'

    resp, msgs = run(c.run_tools("arbiter", [Message("user", "go")], [ToolSpec("lookup", "d", {"type": "object"})],
                                 execute, sb.new_turn()))
    assert ran == ["lookup"] and resp.content == "fin"
    err = json.loads(next(m for m in msgs if m.role == "tool").content)["error"]
    assert err["code"] == "tool_not_allowed" and "lookup" in err["message"]


@pytest.mark.parametrize('arguments', [[{},{}],[{'x':1},{'x':2}]])
def test_invalid_tool_arguments_stop_after_two_rounds_without_inventing_results(arguments):
    c,sb=fake_client([{'tool':'t','arguments':arg} for arg in arguments]+['not reached'])
    executed=[]
    async def invalid(name,args):
        executed.append(args)
        return '{"error":{"code":"validation_error"}}'
    with pytest.raises(InvalidModelOutput) as error:
        run(c.run_tools('arbiter',[Message('user','go')],[ToolSpec('t','d',{'type':'object'})],invalid,sb.new_turn()))
    assert error.value.reason=='tool_no_progress' and len(c.provider.requests)==2
    assert len(executed)==len({json.dumps(arg,sort_keys=True) for arg in arguments})


def test_narrator_stalled_tools_finish_with_a_narration_without_tools():
    """YVE-301 : deux séries d'appels d'outils en échec (réplique de PNJ, contenu en direct) faisaient échouer le tour
    devant les joueurs ; le narrateur, dont les outils ne font qu'enrichir, écrit alors sa narration sans outils."""
    c,sb=fake_client([{'tool':'t','arguments':{'x':1}},{'tool':'t','arguments':{'x':2}},'La brume se lève.'])
    async def invalid(name,args):
        return '{"error":{"code":"validation_error"}}'
    resp,msgs=run(c.run_tools('narrator',[Message('user','go')],[ToolSpec('t','d',{'type':'object'})],invalid,
                              sb.new_turn(),finish_without_tools=True))
    assert resp.content=='La brume se lève.' and len(c.provider.requests)==3
    assert not c.provider.requests[-1].tools and 'without' in c.provider.requests[-1].messages[-1].content
