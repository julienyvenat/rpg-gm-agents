"""Erreurs de clé LLM guidées (api_key_missing, llm_rejected 401) et `play --fake` en production."""
import asyncio

import httpx
import pytest

from rpg_gm_agents import harness
from rpg_gm_agents.cli import main
from rpg_gm_agents.config import Settings
from rpg_gm_agents.errors import ConfigError, LLMUnavailable
from rpg_gm_agents.llm.factory import make_provider
from rpg_gm_agents.llm.gemini import GeminiProvider
from rpg_gm_agents.llm.openai_compat import OpenAICompatProvider
from rpg_gm_agents.llm.types import LLMRequest, Message

SECRET = "sk-SENTINEL-SECRET"
SCRIPT = {"characters": [{"name": "Elarion"}], "turns": [{"actor": 0, "text": "Je regarde autour de moi."}],
          "llm": []}


def _req():
    return LLMRequest("m", [Message("user", "u")])


@pytest.mark.parametrize("provider,url", [("openai", "platform.openai.com"), ("openrouter", "openrouter.ai"),
                                          ("gemini", "aistudio.google.com")])
def test_api_key_missing_is_guided(provider, url):
    with pytest.raises(ConfigError) as e:
        make_provider(Settings.from_env({"LLM_PROVIDER": provider}))
    msg = str(e.value)
    assert e.value.reason == "api_key_missing"
    assert f"{provider.upper()}_API_KEY" in msg and url in msg and "environment variable" in msg


@pytest.mark.parametrize("make", [
    lambda c: OpenAICompatProvider("openai", SECRET, client=c),
    lambda c: OpenAICompatProvider("openrouter", SECRET, client=c),
    lambda c: GeminiProvider(SECRET, client=c)])
def test_llm_rejected_401_is_guided_without_key(make):
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(401, text=f"bad key {SECRET} and prompt text")))
    p = make(client)
    with pytest.raises(LLMUnavailable) as e:
        asyncio.run(p.complete(_req()))
    msg = str(e.value)
    assert e.value.reason == "llm_rejected" and "HTTP 401" in msg
    assert f"{p.name.upper()}_API_KEY" in msg and "restart" in msg
    assert SECRET not in msg and "prompt" not in msg


def test_other_4xx_keeps_generic_message():
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(400, text="x")))
    with pytest.raises(LLMUnavailable) as e:
        asyncio.run(OpenAICompatProvider("openai", SECRET, client=client).complete(_req()))
    assert e.value.reason == "llm_rejected" and "HTTP 400" in str(e.value) and "API_KEY" not in str(e.value)


def test_run_fake_refuses_production():
    with pytest.raises(ConfigError) as e:
        harness.run_fake(SCRIPT, {"GM_AGENTS_ENV": "production"})
    assert e.value.reason == "fake_in_production"
    with pytest.raises(ConfigError) as e:
        harness.run_fake(SCRIPT, {"GM_AGENTS_ENV": "prod"})
    assert e.value.reason == "bad_env"


def test_run_fake_allowed_in_dev():
    assert harness.run_fake(SCRIPT, {"GM_AGENTS_ENV": "dev"}) is not None
    assert harness.run_fake(SCRIPT, {}) is not None  # défaut : dev


def test_cli_play_fake_production_exits_2(tmp_path, monkeypatch, capsys):
    f = tmp_path / "s.json"
    f.write_text('{"characters":[{"name":"E"}],"turns":[{"actor":0,"text":"x"}],"llm":[]}', encoding="utf-8")
    monkeypatch.setenv("GM_AGENTS_ENV", "production")
    assert main(["play", "--fake", str(f)]) == 2
    err = capsys.readouterr().err
    assert "fake_in_production" in err and "Traceback" not in err
