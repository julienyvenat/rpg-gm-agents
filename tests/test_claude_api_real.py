"""Appels réels à Claude API (CDC Claude API, §13) : une poignée d'appels Claude Haiku 5.5, un par type d'appel des agents.

Jamais en intégration continue (CA-18) : ignorés sans ANTHROPIC_API_KEY. À lancer seulement quand une tâche le demande
(CA-19), avec un plafond : chaque test tient sous 0,01 $ en Haiku 5.5 et le tout sous 2 $ (CA-5).
    ANTHROPIC_API_KEY=… .venv/bin/python -m pytest -q tests/test_claude_api_real.py
"""
import asyncio
import os

import pytest
from pydantic import BaseModel

from rpg_gm_agents.config import Limits, Price, Settings
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.factory import make_provider
from rpg_gm_agents.llm.types import Message, ToolSpec

pytestmark = pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="appels réels : ANTHROPIC_API_KEY absente")

MODEL = os.environ.get("CLAUDE_REAL_MODEL", "claude-haiku-5-5")
PRICE = Price(0.10, 0.50, cache_read=0.01, cache_write=0.125)  # USD par million, prompts < 100 000 jetons
CAP = Limits(max_tokens_per_turn=60_000, max_tokens_per_session=200_000, max_eur_per_turn=0.05, max_eur_per_session=0.20)
# Consignes assez longues pour dépasser le minimum de cache de Haiku 5.5 (512 jetons) : le 2e appel doit lire le cache.
LONG_SYSTEM = ("Tu es l'arbitre d'une partie de jeu de rôle (SRD 5.2.1). Réponds en français, brièvement. "
               + " ".join(f"Règle {i} : un test de caractéristique réussit quand le total atteint la difficulté {10 + i % 10}."
                          for i in range(60)))


@pytest.fixture(scope="module")
def llm():
    settings = Settings.from_env({**os.environ, "LLM_PROVIDER": "anthropic", "GM_AGENTS_ENV": "dev"})
    settings = Settings(**{**settings.__dict__, "models": {r: MODEL for r in ("router", "arbiter", "narrator", "memory",
                                                                             "director")},
                           "prices": {MODEL: PRICE}})
    return LLMClient(make_provider(settings), settings)


def budget():
    return SessionBudget(CAP).new_turn()


class Intent(BaseModel):
    intent: str
    target: str | None = None


def test_structured_output_router(llm):
    out = asyncio.run(llm.structured("router", [
        Message("system", "Classe le texte du joueur : intent parmi action, roleplay, system, ignore ; target = cible ou null."),
        Message("user", "Je frappe le gobelin avec ma hache.")], Intent, budget(), max_tokens=400))
    assert out.intent == "action"


def test_tool_loop_arbiter(llm):
    tools = [ToolSpec("get_character", "Lire la fiche d'un personnage (points de vie, CA).",
                      {"type": "object", "properties": {"ident": {"type": "string"}}, "required": ["ident"]})]
    seen = []

    async def execute(name, args):
        seen.append((name, args))
        return '{"name": "Elarion", "hp": 12, "ac": 15}'
    resp, msgs = asyncio.run(llm.run_tools("arbiter", [
        Message("system", "Tu es l'arbitre. Lis toujours la fiche avec get_character avant de répondre."),
        Message("user", "Combien de points de vie a le personnage pc/elarion ?")], tools, execute, budget(), max_tokens=600))
    assert seen and seen[0][0] == "get_character" and "12" in (resp.content or "")


def test_free_text_narrator_and_cache_read(llm):
    msgs = [Message("system", LONG_SYSTEM), Message("user", "Décris en une phrase une taverne au crépuscule.")]
    first = asyncio.run(llm.complete("narrator", msgs, budget(), max_tokens=300))
    second = asyncio.run(llm.complete("narrator", msgs[:1] + [Message("user", "Décris en une phrase un pont de pierre.")],
                                      budget(), max_tokens=300))
    assert first.content and second.content
    assert first.usage.cache_write_tokens + first.usage.cache_read_tokens > 0
    assert second.usage.cache_read_tokens > 0  # tokens en cache visibles dans le suivi
    assert sum(c.cost_eur for c in llm.calls) < 0.05
