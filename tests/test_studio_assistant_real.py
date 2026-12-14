"""IA intégrée au Studio (lot 7) contre les VRAIS hub, codex et rules : le jeton Studio du membre (audience rpg-codex,
émis par le vrai hub) est vérifié ici puis porté au vrai codex par MCP ; le bilan lu par l'IA est celui du Studio.

Seul le fournisseur IA du membre est remplacé par un script. Ignoré si les services frères manquent."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from rpg_gm_agents.api.app import create_app
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.types import LLMResponse, ToolCall
from rpg_gm_agents.services import build_services
from tests.support.real_stack import EDITION, missing_reason
from tests.test_real_services import real_env, stack  # noqa: F401 (fixture)

pytestmark = pytest.mark.skipif(missing_reason() is not None, reason=missing_reason() or "")
U = "universe/studio-brume"
KEY = "sk-or-v1-member-real-key"


def calls(*items):
    return LLMResponse(tool_calls=[ToolCall(f"c{i}", name, args) for i, (name, args) in enumerate(items)])


def test_studio_assistant_writes_with_the_member_studio_token_on_the_real_stack(stack, tmp_path):
    services = build_services(env=real_env(stack, tmp_path / "gm.sqlite") | {"GM_AGENTS_MEDIA": "off"})
    providers = []

    def script(*items):
        def make(name, key):
            assert (name, key) == ("openrouter", KEY)  # la clé du membre, jamais une clé de la plateforme
            providers.append(FakeProvider(list(items)))
            return providers[-1]
        services.studio_assistant.provider_factory = make

    def ask(token, text="Crée l'univers des Brumes avec Trouville."):
        return client.post("/api/v1/studio/assistant", headers={"Authorization": f"Bearer {token}"}, json={
            "universe_id": U, "conversation_id": "studio-real", "provider": "openrouter", "model": "openrouter/auto",
            "api_key": KEY, "messages": [{"role": "user", "content": text}]})

    admin = stack.user_token("admin", "codex")
    with TestClient(create_app(services)) as client:
        script(calls(("creator_create_universe", {"name": {"fr": "Brumes", "en": "Mists"}, "edition_id": EDITION,
                                                  "description": {"fr": "Archipel sombre."}})),
               calls(("creator_create_entity", {"entity": {"id": "location/trouville", "universe_id": U, "type": "location",
                                                           "name": {"fr": "Trouville", "en": "Trouville"}}})),
               calls(("creator_get_universe_dashboard", {})), "Trouville est créée.")
        response = ask(admin)
        assert response.status_code == 200, response.text
        out = response.json()
        assert out["reply"] == "Trouville est créée."
        assert out["writes"] == [{"tool": "creator_create_universe", "ok": True}, {"tool": "creator_create_entity", "ok": True}]
        # Le bilan lu par l'IA est celui que le Studio affiche (même calcul du codex, même empreinte).
        board = next(json.loads(m.content) for m in providers[-1].requests[-1].messages
                     if m.role == "tool" and m.name == "creator_get_universe_dashboard")
        studio = httpx.get(stack.urls["codex"] + "/api/v1/universes/studio-brume/dashboard",
                           headers={"Authorization": f"Bearer {admin}"}).json()
        assert board["fingerprint"] == studio["fingerprint"]
        assert any(gap.get("entity_id") == "location/trouville" for gap in studio["gaps"])
        # Écritures de l'IA dans la conversation du Studio, annulables.
        journal = httpx.get(stack.urls["codex"] + "/api/v1/universes/studio-brume/conversations",
                            params={"conversation_id": "studio-real"}, headers={"Authorization": f"Bearer {admin}"}).json()
        assert journal["items"][0]["undoable"] == 1  # le lieu ; la création de l'univers n'est pas annulable

        # Un membre non invité n'écrit rien ; un jeton d'une autre audience est refusé avant tout appel.
        stack.hub_cmd(op="member", user="eve")
        script(calls(("creator_create_entity", {"entity": {"id": "location/phare", "universe_id": U, "type": "location",
                                                           "name": {"fr": "Phare", "en": "Lighthouse"}}})), "Refusé.")
        out = ask(stack.user_token("eve", "codex")).json()
        assert out["writes"] == [{"tool": "creator_create_entity", "ok": False, "error": "not_found"}]
        assert ask(stack.user_token("admin", "gm-agents")).status_code == 401
