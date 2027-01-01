"""IA intégrée au Studio avec la clé du membre (CDC « Créer un univers par chat », lot 7, UC-1).

Le Studio du codex relaie ici le message du créateur : `POST /api/v1/studio/assistant`, avec le jeton utilisateur du
codex du membre (celui de sa session Studio) et SA clé de fournisseur IA (OpenRouter ou OpenAI). La boucle d'outils
tourne ici, avec le même guide (`creator_guide`) et les mêmes outils `creator_*` que la voie Claude (profil
« créateur d'univers » de la passerelle) :
- la plateforme ne fournit aucune clé : celle du membre sert le temps de la requête, n'est ni stockée ni journalisée ;
  aucun budget ni coût n'est imputé à la plateforme ;
- chaque appel au codex porte le jeton du membre : le codex y applique ses droits (créateur et co-créateurs) et ses
  validations, et note la provenance « ai » avec la conversation, comme pour Claude ;
- l'univers est celui ouvert dans le Studio : `universe_id` est imposé à chaque outil, `conversation_id` aussi.
  Le jeton relayé est celui de la session Studio : il vaut pour tous les univers du membre (le codex y vérifie le rôle
  à chaque écriture), contrairement au jeton limité à un univers de la voie Claude ; le pinning est fait ici ;
- une seule requête à la fois par membre ; échéance globale de 240 s (le codex attend 300 s) : au-delà, l'IA s'arrête
  et rend les écritures déjà faites (`stopped: "deadline"`).
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Callable, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from rpg_gm_agents import creator_guide
from rpg_gm_agents.claude_creator import CONV, CREATOR_TOOLS, INSTRUCTIONS, UNIVERSE_ID, CreatorError, CreatorProfile
from rpg_gm_agents.errors import GMError, TooManyRequests, Unauthorized, UpstreamUnavailable, ValidationFailed
from rpg_gm_agents.llm.openai_compat import OpenAICompatProvider
from rpg_gm_agents.llm.types import LLMProvider, LLMRequest, Message, ToolSpec
from rpg_gm_agents.logging_utils import log_event

PROVIDERS = ("openrouter", "openai")
MAX_ROUNDS = 16  # appels de modèle par message du créateur ; au-delà, l'IA s'arrête et le dit (« continue » reprend)
DEADLINE_S = 240.0  # sous les 300 s d'attente du codex : le créateur voit toujours ce qui a été écrit
READS = ("creator_get_", "creator_list_")
# Sans liste des univers : l'assistant travaille dans l'univers ouvert dans le Studio, et nulle part ailleurs.
TOOLS = tuple(t for t in CREATOR_TOOLS if t.name not in ("creator_list_universes", "creator_get_map_3d_kit",
                                                         "creator_import_map_3d", "creator_get_map_3d_import"))  # pas de Blender dans le Studio


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=8000)


class AssistantBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    universe_id: str = Field(pattern=UNIVERSE_ID["pattern"], max_length=128)
    conversation_id: str = Field(pattern=CONV["pattern"])
    lang: Literal["fr", "en"] = "fr"
    provider: Literal["openrouter", "openai"]
    model: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
    api_key: SecretStr = Field(min_length=8, max_length=512)
    messages: list[ChatMessage] = Field(min_length=1, max_length=40)


def make_provider(name: str, api_key: str) -> LLMProvider:
    """Fournisseur du membre : adresse fixe du fournisseur (jamais une URL fournie par le client)."""
    return OpenAICompatProvider(name, api_key, client=httpx.AsyncClient(timeout=120, trust_env=False))


class _MemberToken:
    """Jeton du codex pour CreatorProfile : celui du membre, seulement pour l'univers ouvert dans le Studio."""

    def __init__(self, token: str, universe_id: str):
        self.value, self.universe_id = token, universe_id

    async def token(self, _unused: str, universe_id: str | None) -> str:
        if universe_id not in (None, self.universe_id):
            raise CreatorError({"code": "forbidden"})
        return self.value


def _spec(tool) -> ToolSpec:
    schema = tool.schema()
    props = {k: v for k, v in schema["properties"].items() if k not in ("universe_id", "lang", "conversation_id")}
    required = [r for r in schema["required"] if r in props]
    return ToolSpec(tool.name, tool.description, {**schema, "properties": props, "required": required})


SPECS = [_spec(t) for t in TOOLS]
BY_NAME = {t.name: t for t in TOOLS}


def system_prompt(body: AssistantBody, guide: str) -> str:
    fr = body.lang == "fr"
    lead = ("Tu es l'IA de création d'univers intégrée au Studio. Tu travailles UNIQUEMENT dans l'univers "
            f"{body.universe_id} (il est déjà choisi : n'indique jamais universe_id ni conversation_id). "
            "Réponds en français, brièvement, et pose les questions du guide une étape à la fois."
            if fr else
            "You are the universe-creation AI built into the Studio. You work ONLY in universe "
            f"{body.universe_id} (already chosen: never pass universe_id or conversation_id). Answer in English, "
            "briefly, and ask the guide questions one step at a time.")
    return f"{lead}\n\n{INSTRUCTIONS}\n\n{guide}"


class StudioAssistant:
    def __init__(self, registry, *, provider_factory: Callable[[str, str], LLMProvider] | None = None,
                 max_rounds: int = MAX_ROUNDS, deadline_s: float = DEADLINE_S):
        self.registry, self.max_rounds, self.deadline_s = registry, max_rounds, deadline_s
        self.provider_factory = provider_factory or make_provider
        self.clock = time.monotonic
        self.busy: set[str] = set()  # membres dont une requête est en cours

    async def reply(self, codex_token: str, sub: str, body: AssistantBody, rid: str) -> dict[str, Any]:
        if sub in self.busy:
            raise TooManyRequests("A request of this member is already running", reason="assistant_busy")
        self.busy.add(sub)
        try:
            return await self._reply(codex_token, body, rid)
        finally:
            self.busy.discard(sub)

    async def _reply(self, codex_token: str, body: AssistantBody, rid: str) -> dict[str, Any]:
        end = self.clock() + self.deadline_s
        profile = CreatorProfile(self.registry, _MemberToken(codex_token, body.universe_id))
        try:
            guide = (await profile.guide("", body.universe_id, body.lang, None, rid))["guide"]
        except CreatorError as error:
            raise UpstreamUnavailable(reason=str(error.error.get("code") or "upstream_error")) from None
        messages = [Message("system", system_prompt(body, guide))] + [Message(m.role, m.content) for m in body.messages]
        provider = self.provider_factory(body.provider, body.api_key.get_secret_value())
        writes: list[dict[str, Any]] = []
        try:
            for _ in range(self.max_rounds):
                remaining = end - self.clock()
                if remaining <= 0:
                    return self._result(None, writes, rid, stopped="deadline")
                try:
                    response = await asyncio.wait_for(provider.complete(LLMRequest(
                        model=body.model, messages=messages, tools=SPECS, max_tokens=2048, temperature=None,
                        role="studio_assistant")), remaining)
                except asyncio.TimeoutError:
                    return self._result(None, writes, rid, stopped="deadline")
                except GMError as error:
                    if not writes:
                        raise _member_error(body.provider, error) from None
                    return self._result(None, writes, rid, stopped=_member_error(body.provider, error).reason)
                if not response.tool_calls:
                    return self._result(response.content or "", writes, rid)
                messages.append(Message("assistant", response.content, tool_calls=response.tool_calls))
                for call in response.tool_calls:
                    out = await self._run(profile, body, call.name, call.arguments, rid)
                    if not call.name.startswith(READS):
                        writes.append({"tool": call.name, "ok": "error" not in out,
                                       **({"error": out["error"].get("code")} if "error" in out else {})})
                    messages.append(Message("tool", json.dumps(out, ensure_ascii=False), tool_call_id=call.id, name=call.name))
            return self._result(None, writes, rid, stopped="max_rounds")
        finally:
            close = getattr(provider, "aclose", None)
            if close is not None:
                await close()

    async def _run(self, profile: CreatorProfile, body: AssistantBody, name: str, arguments: Any,
                   rid: str) -> dict[str, Any]:
        tool = BY_NAME.get(name)
        if tool is None or not isinstance(arguments, dict):
            return {"error": {"code": "tool_not_allowed", "message": "Unknown tool. Use only the creator_* tools listed."}}
        arguments = {k: v for k, v in arguments.items() if k not in ("universe_id", "lang", "conversation_id")}
        arguments |= {"universe_id": body.universe_id, "lang": body.lang}
        if "conversation_id" in tool.properties:
            arguments["conversation_id"] = body.conversation_id
        try:
            result = await profile.call("", tool, arguments, rid)
        except CreatorError as error:
            return {"error": error.error}
        except GMError as error:
            return {"error": {"code": error.code, **({"reason": error.reason} if error.reason else {})}}
        return result.structured_content or {}

    @staticmethod
    def _result(reply: str | None, writes: list[dict[str, Any]], rid: str, *, stopped: str | None = None) -> dict[str, Any]:
        log_event("studio_assistant.reply", rows=len(writes), reason=stopped or "")
        return {"reply": reply, "writes": writes, "stopped": stopped, "request_id": rid}


def _member_error(provider: str, error: GMError) -> GMError:
    """Refus du fournisseur du membre : message pour le membre (sa clé, son crédit, son modèle), jamais la clé."""
    if error.reason == "llm_rejected":
        return ValidationFailed(f"The {provider} provider refused your AI key or model (check the key, its credit and "
                                "the model name)", reason="member_key_rejected")
    return error


async def codex_user(auth, request) -> tuple[str, str]:
    """Jeton Bearer = jeton UTILISATEUR du codex du membre (audience rpg-codex), vérifié ici par le JWKS du hub ;
    il n'est utilisé que pour appeler le codex, qui y revérifie les droits du membre à chaque outil. Rend (jeton, sub)."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token or auth.jwks is None or not auth.issuer:
        raise Unauthorized("Authentication required")
    try:
        claims = await auth.jwks.verify(token, issuer=auth.issuer, audience="rpg-codex")
    except Exception:  # noqa: BLE001 - tout jeton invalide est un refus d'authentification
        raise Unauthorized("Authentication required") from None
    if claims.get("token_use") != "user":
        raise Unauthorized("A member token is required")
    return token, claims["sub"]
