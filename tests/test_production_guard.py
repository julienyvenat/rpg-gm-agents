"""Garde-fou de production (CDC Claude API, lot 4, CA-16) : la clé Claude API de test fait refuser le démarrage.

La clé (`ANTHROPIC_API_KEY`) n'est admise qu'en dev et en préprod (`GM_AGENTS_DEPLOYMENT=preprod`, posé par le compose de
rpg-platform d'après `RPG_IMAGE_TAG`). Aucun appel réseau : le refus a lieu à la lecture de la configuration.
"""
import pytest

from rpg_gm_agents.cli import main
from rpg_gm_agents.config import Settings
from rpg_gm_agents.errors import ConfigError

SECRET = "sk-ant-SENTINEL-SECRET"
PROD = {"GM_AGENTS_ENV": "production", "LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "sk-or"}


@pytest.mark.parametrize("extra", [
    {"ANTHROPIC_API_KEY": SECRET},
    {"ANTHROPIC_API_KEY": SECRET, "LLM_PROVIDER": "anthropic"},
    {"ANTHROPIC_API_KEY": SECRET, "GM_AGENTS_DEPLOYMENT": "production"},
    {"ANTHROPIC_API_KEY": SECRET, "GM_AGENTS_DEPLOYMENT": "local"},
    {"ANTHROPIC_API_KEY": f"  {SECRET}\n"},
])
def test_production_refuses_the_claude_test_key(extra):
    with pytest.raises(ConfigError) as e:
        Settings.from_env({**PROD, **extra})
    assert e.value.reason == "claude_test_key_in_production"
    msg = str(e.value)
    assert "ANTHROPIC_API_KEY" in msg and SECRET not in msg


@pytest.mark.parametrize("env", [
    {**PROD, "ANTHROPIC_API_KEY": SECRET, "GM_AGENTS_DEPLOYMENT": "preprod"},
    {**PROD, "ANTHROPIC_API_KEY": SECRET, "GM_AGENTS_DEPLOYMENT": " PREPROD "},
    {"GM_AGENTS_ENV": "dev", "LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": SECRET},
    {"LLM_PROVIDER": "fake", "ANTHROPIC_API_KEY": SECRET},
    {**PROD, "LLM_PROVIDER": "none", "ANTHROPIC_API_KEY": "  "},
    {**PROD, "LLM_PROVIDER": "none"},  # production : aucun fournisseur du serveur (FIP-3, docs/member-providers.md)
])
def test_key_allowed_in_preprod_and_dev_and_absent_key_is_fine(env):
    assert Settings.from_env(env).env in ("dev", "production")


def test_serve_refuses_to_start_in_production_with_the_key(monkeypatch, capsys):
    for k, v in {**PROD, "ANTHROPIC_API_KEY": SECRET}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("GM_AGENTS_DEPLOYMENT", raising=False)
    assert main(["serve"]) == 2
    err = capsys.readouterr().err
    assert "claude_test_key_in_production" in err and SECRET not in err and "Traceback" not in err


def test_costs_command_refused_too(monkeypatch, capsys):
    for k, v in {**PROD, "ANTHROPIC_API_KEY": SECRET}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("GM_AGENTS_DEPLOYMENT", raising=False)
    assert main(["costs"]) == 2
    err = capsys.readouterr().err
    assert "Claude API test credit" in err and SECRET not in err
