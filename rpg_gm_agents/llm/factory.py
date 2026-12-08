from __future__ import annotations

import httpx

from rpg_gm_agents.config import Settings
from rpg_gm_agents.llm.claude_api import ClaudeProvider
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.gemini import GeminiProvider
from rpg_gm_agents.llm.openai_compat import OpenAICompatProvider
from rpg_gm_agents.llm.reactive import ReactiveFakeProvider
from rpg_gm_agents.errors import LLMUnavailable
from rpg_gm_agents.llm.types import LLMProvider, LLMRequest, LLMResponse


class NoProvider:
    """LLM_PROVIDER=none : le serveur ne fournit aucun modèle (production, FIP-3). Seule une partie dont l'hôte a choisi le
    fournisseur d'un membre appelle un modèle (llm/members.py) ; tout autre appel est refusé, sans réseau."""
    name = "none"

    async def complete(self, request: LLMRequest) -> LLMResponse:
        raise LLMUnavailable("No AI provider is configured on this server", reason="no_ai_provider")


def make_provider(settings: Settings, *, http: httpx.AsyncClient | None = None, allow_batch: bool = False) -> LLMProvider:
    """`allow_batch` : seul le banc d'évaluation accepte des réponses différées (ANTHROPIC_BATCH=on)."""
    settings.validate_free_only()
    p = settings.provider
    if p == "fake":
        return ReactiveFakeProvider()  # répond seul, sans réseau ; le banc garde le FakeProvider scripté
    if p == "none":
        return NoProvider()
    key = settings.api_key()
    url = settings.base_urls.get(p)
    if p == "anthropic":
        return ClaudeProvider(key, base_url=url, timeout=settings.timeout_s, effort=settings.anthropic_effort,
                              thinking=settings.anthropic_thinking, batch=allow_batch and settings.anthropic_batch)
    if p == "gemini":
        return GeminiProvider(key, base_url=url, timeout=settings.timeout_s, client=http)
    return OpenAICompatProvider(p, key, base_url=url, timeout=settings.timeout_s, client=http, free_only=settings.free_only)


def make_client(settings: Settings | None = None, provider: LLMProvider | None = None) -> LLMClient:
    settings = settings or Settings.from_env()
    settings.validate_free_only()
    return LLMClient(provider or make_provider(settings), settings)
