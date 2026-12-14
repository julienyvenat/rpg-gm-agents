"""IA intégrée au Studio avec la clé du membre (CDC « Créer un univers par chat », lot 7, UC-1).

Même guide et mêmes outils `creator_*` que la voie Claude ; clé du membre seulement (aucune clé de la plateforme) ;
jeton utilisateur du codex du membre, univers imposé ; erreurs de clé pour le membre, sans la clé."""
import json
import logging

import pytest

from rpg_gm_agents import studio_assistant
from rpg_gm_agents.errors import LLMUnavailable
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.types import LLMResponse, ToolCall
from rpg_gm_agents.mcp_clients.backend import CallableBackend
from rpg_gm_agents.mcp_clients.tokens import unverified_claims
from tests.support.env import Env
from tests.test_claude_creator import FakeCodex

UNIVERSE = "universe/brumes"
KEY = "sk-or-v1-member-secret-key"


class Member(FakeCodex):
    """Le codex vu avec le jeton Studio du membre (non limité à un univers) : le faux codex reçoit `codex|sub|univers`."""

    def __call__(self, tool, args, token):
        sub = unverified_claims(token)["sub"]
        out = super().__call__(tool, args, f"codex|{sub}|{args.get('universe_id', '*')}")
        self.calls[-1] = (tool, dict(args), token)
        return out


def calls(*items):
    return LLMResponse(tool_calls=[ToolCall(f"c{i}", name, args) for i, (name, args) in enumerate(items)])


@pytest.fixture
def setup(tmp_path):
    env = Env(tmp_path)
    codex = Member()
    env.services.registry._backends["codex"] = CallableBackend(codex)
    providers = []

    def factory(script):
        def make(name, key):
            provider = FakeProvider(list(script))
            providers.append((name, key, provider))
            return provider
        env.services.studio_assistant.provider_factory = make
    yield env, codex, providers, factory


def ctoken(env, sub="user/celia", **kw):
    return env.issuer.mint(sub=sub, aud=kw.pop("aud", "rpg-codex"), scope=("codex:read", "codex:write"), campaigns={}, **kw)


def ask(env, text="Je veux créer un univers de brumes.", token=None, **over):
    body = {"universe_id": UNIVERSE, "conversation_id": "studio-1", "lang": "fr", "provider": "openrouter",
            "model": "openrouter/auto", "api_key": KEY, "messages": [{"role": "user", "content": text}]} | over
    return env.client.post("/api/v1/studio/assistant", json=body,
                           headers={"Authorization": f"Bearer {token or ctoken(env)}"})


def test_member_key_same_guide_and_tools_writes_in_the_studio_universe(setup, caplog):
    env, codex, providers, factory = setup
    factory([calls(("creator_create_universe", {"name": {"fr": "Brumes"}, "edition_id": "dnd5e-srd-5.2.1",
                                                "universe_id": "universe/autre", "conversation_id": "volé"})),
             calls(("creator_create_entity", {"entity": {"id": "location/port", "type": "location", "name": {"fr": "Port"}}}),
                   ("creator_get_universe", {})),
             "Univers créé avec son premier lieu."])
    caplog.set_level(logging.INFO)
    response = ask(env)
    assert response.status_code == 200, response.text
    out = response.json()
    assert out["reply"] == "Univers créé avec son premier lieu." and out["stopped"] is None
    assert out["writes"] == [{"tool": "creator_create_universe", "ok": True}, {"tool": "creator_create_entity", "ok": True}]
    # La clé du membre, pour son fournisseur ; aucune autre clé.
    (name, key, provider), = providers
    assert (name, key) == ("openrouter", KEY)
    request = provider.requests[0]
    assert request.model == "openrouter/auto"
    # Même guide que la passerelle Claude (avec l'avancement de l'univers), mêmes outils creator_* sauf la liste des univers.
    assert "Système de règles" in request.messages[0].content and UNIVERSE in request.messages[0].content
    names = {t.name for t in request.tools}
    assert {"creator_get_guide", "creator_create_entity", "creator_get_universe_dashboard"} <= names
    assert "creator_list_universes" not in names
    assert all("universe_id" not in t.parameters["properties"] for t in request.tools)
    # Univers et conversation imposés, jeton du membre transmis au codex.
    writes = [(t, a) for t, a, _ in codex.calls if t in ("create_universe", "create_entity")]
    assert [a["universe_id"] for _, a in writes] == [UNIVERSE, UNIVERSE]
    assert [a["conversation_id"] for _, a in writes] == ["studio-1", "studio-1"]
    assert {unverified_claims(tok)["sub"] for _, _, tok in codex.calls} == {"user/celia"}
    assert codex.universes[UNIVERSE]["entities"]["location/port"]["conversation_id"] == "studio-1"
    assert KEY not in caplog.text


def test_validation_errors_go_back_to_the_ai_which_corrects_itself(setup):
    env, codex, providers, factory = setup
    codex.universes[UNIVERSE] = {"owner": "user/celia", "co": set(), "revision": 1, "edition_id": "dnd5e-srd-5.2.1",
                                 "name": {"fr": "Brumes"}, "description": None, "entities": {}}
    bad = {"id": "npc/ilda", "type": "npc", "name": {"fr": "Ilda"}, "data": {"race_id": "location/port"}}
    factory([calls(("creator_create_entity", {"entity": bad})),
             calls(("creator_create_entity", {"entity": bad | {"data": {"race_id": "race/humain"}}})), "Ilda est là."])
    out = ask(env).json()
    assert out["writes"] == [{"tool": "creator_create_entity", "ok": False, "error": "validation_error"},
                             {"tool": "creator_create_entity", "ok": True}]
    first = next(m for m in providers[0][2].requests[-1].messages if m.role == "tool")
    assert "wrong_reference_type" in first.content  # le détail du codex, pour que l'IA corrige


def test_other_members_universe_is_refused_by_the_codex(setup):
    env, codex, providers, factory = setup
    codex.universes[UNIVERSE] = {"owner": "user/cora", "co": set(), "revision": 1, "edition_id": "dnd5e-srd-5.2.1",
                                 "name": {"fr": "Brumes"}, "description": None, "entities": {}}
    factory([calls(("creator_create_entity", {"entity": {"id": "location/x", "type": "location", "name": {"fr": "X"}}})),
             "Je n'ai pas pu écrire."])
    out = ask(env, token=ctoken(env, sub="user/eve")).json()
    assert out["writes"] == [{"tool": "creator_create_entity", "ok": False, "error": "not_found"}]
    assert codex.universes[UNIVERSE]["entities"] == {}
    codex.universes[UNIVERSE]["co"].add("user/eve")  # co-créatrice invitée : autorisée
    factory([calls(("creator_create_entity", {"entity": {"id": "location/x", "type": "location", "name": {"fr": "X"}}})),
             "Fait."])
    assert ask(env, token=ctoken(env, sub="user/eve")).json()["writes"][0]["ok"] is True


@pytest.mark.parametrize("token", ["none", "gm-agents-audience", "service", "expired"])
def test_only_a_member_codex_token_is_accepted(setup, token):
    env, codex, providers, factory = setup
    factory(["jamais"])
    headers = {} if token == "none" else {"Authorization": "Bearer " + {
        "gm-agents-audience": ctoken(env, aud="rpg-gm-agents"),
        "service": ctoken(env, use="service"),
        "expired": ctoken(env, ttl=-60)}[token]}
    response = env.client.post("/api/v1/studio/assistant", headers=headers, json={
        "universe_id": UNIVERSE, "conversation_id": "c", "provider": "openrouter", "model": "m", "api_key": KEY,
        "messages": [{"role": "user", "content": "x"}]})
    assert response.status_code == 401 and not providers and not codex.calls


def test_rejected_member_key_is_reported_without_the_key(setup):
    env, codex, providers, factory = setup
    factory([LLMUnavailable("refused", reason="llm_rejected")])
    response = ask(env)
    assert response.status_code == 422
    assert response.json()["error"]["details"] == [{"code": "member_key_rejected"}]
    assert KEY not in response.text


def test_invalid_body_never_echoes_the_key_and_no_platform_provider(setup):
    env, codex, providers, factory = setup
    factory(["x"])
    response = ask(env, provider="anthropic")
    assert response.status_code == 422 and KEY not in response.text and not providers


def test_round_cap_stops_and_reports_the_writes_done(setup):
    env, codex, providers, factory = setup
    env.services.studio_assistant.max_rounds = 2
    factory([calls(("creator_create_universe", {"name": {"fr": "Brumes"}, "edition_id": "dnd5e-srd-5.2.1"})),
             calls(("creator_get_guide", {}))])
    out = ask(env).json()
    assert out["stopped"] == "max_rounds" and out["reply"] is None
    assert out["writes"] == [{"tool": "creator_create_universe", "ok": True}]


def test_unknown_tool_is_never_run(setup):
    env, codex, providers, factory = setup
    factory([calls(("creator_list_universes", {}), ("roll_dice", {"expression": "1d20"})), "ok"])
    out = ask(env).json()
    assert out["reply"] == "ok" and not codex.calls[1:]  # seule la lecture du guide a touché le codex
    sent = [json.loads(m.content) for m in providers[0][2].requests[-1].messages if m.role == "tool"]
    assert {s["error"]["code"] for s in sent} == {"tool_not_allowed"}


def test_overall_deadline_stops_with_the_writes_already_done(setup):
    """Le codex attend 300 s au plus : passé l'échéance (240 s par défaut), l'IA s'arrête et rend ce qu'elle a écrit."""
    env, codex, providers, factory = setup
    assistant = env.services.studio_assistant
    clock = iter([0.0, 0.0, 500.0, 500.0])
    assistant.clock = lambda: next(clock)
    factory([calls(("creator_create_universe", {"name": {"fr": "Brumes"}, "edition_id": "dnd5e-srd-5.2.1"})), "jamais"])
    out = ask(env).json()
    assert out["stopped"] == "deadline" and out["writes"] == [{"tool": "creator_create_universe", "ok": True}]
    assert len(providers[0][2].requests) == 1


def test_one_request_at_a_time_per_member(setup):
    env, codex, providers, factory = setup
    assistant = env.services.studio_assistant
    assistant.busy.add("user/celia")
    factory(["jamais"])
    response = ask(env)
    assert response.status_code == 429 and response.json()["error"]["details"] == [{"code": "assistant_busy"}]
    assistant.busy.clear()
    factory(["Bonjour."])
    assert ask(env).json()["reply"] == "Bonjour." and not assistant.busy


def test_codex_unreachable_for_the_guide_is_a_503(setup):
    env, codex, providers, factory = setup
    factory(["jamais"])
    env.services.registry._backends["codex"] = CallableBackend(
        lambda tool, args, token: codex.error("service_unavailable"))
    response = ask(env)
    assert response.status_code == 503 and not providers
