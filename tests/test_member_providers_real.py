"""Fournisseurs d'IA en production, lots 2 et 3, contre le VRAI hub (application chargée en mémoire depuis le dépôt voisin
`../rpg-hub`, ou `GM_AGENTS_HUB_SRC`) : désignation, accord, plafonds, rapprochement et alerte passent par ses vraies
routes ; seul OpenRouter est simulé. Ignoré sans le dépôt du hub (CI de gm-agents)."""
import asyncio
import json
import os
from pathlib import Path
import sys

from cryptography.fernet import Fernet
import httpx
import pytest
from sqlmodel import Session

from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.db import GameSession, make_engine
from rpg_gm_agents.errors import LLMUnavailable
from rpg_gm_agents.llm.budget import SessionBudgets
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.members import HubProviders, MemberRouter
from rpg_gm_agents.llm.types import Message
from rpg_gm_agents.table_dice import TableLink

HUB_SRC = Path(os.environ.get("GM_AGENTS_HUB_SRC") or Path(__file__).resolve().parents[2] / "rpg-hub")
pytestmark = pytest.mark.skipif(not (HUB_SRC / "rpg_hub").is_dir(), reason="dépôt rpg-hub voisin absent")


@pytest.fixture
def hub_code():
    """Le code du hub, chargé le temps du test : ses tables sortent ensuite des métadonnées SQLModel partagées (sinon
    les bases de gm-agents des tests suivants recevraient des tables du hub aux clés étrangères introuvables)."""
    from sqlmodel import SQLModel
    before, paths = set(SQLModel.metadata.tables), [str(HUB_SRC), str(HUB_SRC / "tests")]
    sys.path[:0] = paths
    try:
        pytest.importorskip("rpg_hub.core.providers", reason="dépendances du hub absentes")
        yield
    finally:
        for name in set(SQLModel.metadata.tables) - before:
            SQLModel.metadata.remove(SQLModel.metadata.tables[name])
        for path in paths:
            sys.path.remove(path)

KEY = "sk-or-v1-SECRET-real-hub-key-Ab12"
MODEL = "anthropic/claude-haiku-5.5"


class Tokens:
    def __init__(self, app, secret):
        self.app, self.secret = app, secret

    async def token(self, audience, scopes, *, view="gm"):
        return self.app.state.issuer.service_token("gm-agents", self.secret, audience, list(scopes))["access_token"]


def test_a_game_runs_on_the_members_openrouter_key_under_her_caps_with_the_real_hub(tmp_path, capfd, hub_code):
    from fastapi.testclient import TestClient
    from rpg_hub.api.app import create_app
    from rpg_hub.config import Settings as HubSettings
    from test_games import Dependencies, FakePlatform, ORIGIN, PASSWORD, UNIVERSE, login
    folder = tmp_path / "keys"
    folder.mkdir(mode=0o700)
    master = folder / "master.key"
    master.write_bytes(Fernet.generate_key())
    master.chmod(0o600)
    hub = create_app(HubSettings(tmp_path, "sqlite:///" + str(tmp_path / "hub.sqlite"), origin=ORIGIN,
                                 provider_key_file=str(master)), dependencies=Dependencies(), platform=FakePlatform())
    accounts = hub.state.accounts
    owner = accounts.bootstrap("hote", PASSWORD)
    accounts.register("alice", PASSWORD, accounts.invite(owner.id))
    hub.state.issuer.rotate()
    _, cookie = accounts.login("hote", PASSWORD, "local")
    secret = hub.state.issuer.register_service(owner.id, cookie, "gm-agents", {"rpg-hub": ["hub:membership"]}, {})
    host, alice = TestClient(hub, base_url=ORIGIN), TestClient(hub, base_url=ORIGIN)
    host_h, alice_h = login(host, "hote"), login(alice, "alice")
    game = host.post("/api/v1/games", headers=host_h, json={
        "universe_ref": UNIVERSE, "edition_id": "dnd5e-srd-5.2.1", "gm_type": "ai", "expected_players": 1,
        "ai": {"mode": "openrouter", "model": MODEL}}).json()
    ident = game["session_id"].removeprefix("session/")
    assert alice.post("/api/v1/join", headers=alice_h, json={"token": game["join_url"].rsplit("/", 1)[1]}).status_code == 200
    alice_id = alice.get("/api/v1/auth/me").json()["user"]["id"]
    assert host.put(f"/api/v1/games/{ident}/ai", headers=host_h,
                    json={"mode": "openrouter", "model": MODEL, "provider_id": alice_id}).status_code == 200

    # gm-agents : la séance liée à la table de cette partie, le routeur sur le vrai hub, OpenRouter simulé.
    engine = make_engine("sqlite://")
    with Session(engine) as s:
        g = GameSession(campaign_ref="hub:" + game["campaign_id"], universe_ref=UNIVERSE, edition_id="srd",
                        owner_sub=owner.id)
        s.add(g)
        s.commit()
        sid = g.id
        s.add(TableLink(session_id=sid, table_session_id=ident, campaign_ref=g.campaign_ref))
        s.commit()
    keys = []

    def openrouter(request):
        keys.append(request.headers["authorization"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "La brume se lève."}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 20000, "completion_tokens": 2000}})
    settings = Settings(provider="none", base_urls={"openrouter": "https://openrouter.test/api/v1"})
    hub_http = httpx.AsyncClient(transport=httpx.ASGITransport(app=hub))
    router = MemberRouter(engine, HubProviders(ORIGIN, Tokens(hub, secret), http=hub_http),
                          Fernet(master.read_bytes()), settings, members_only=True,
                          http=httpx.AsyncClient(transport=httpx.MockTransport(openrouter)))
    llm = LLMClient(FakeProvider([]), settings)
    llm.router = router
    budgets = SessionBudgets()

    def say():
        budget = budgets.get(sid, Limits(10**7, 10**8, 100.0, 1000.0), 0, 0).open_turn()
        router._cache.clear()
        return asyncio.run(llm.complete("narrator", [Message("user", "J'avance dans la brume.")], budget))

    # Sans accord : aucune clé n'est servie, rien n'est envoyé.
    with pytest.raises(LLMUnavailable) as refused:
        say()
    assert refused.value.reason == "ai_provider_not_accepted" and keys == []
    assert refused.value.code == "ai_gm_handed_over"  # lot 4 : sans relève, la table passe la main à l'hôte
    asyncio.run(router.reset(sid))  # l'hôte relance le MJ IA
    alice.put("/api/v1/me/ai-providers/openrouter", headers=alice_h, json={"api_key": KEY})
    consent = alice.get("/api/v1/me/ai-requests").json()["items"][0]["id"].removeprefix("provider-consent/")
    assert alice.post("/api/v1/me/ai-requests/" + consent, headers=alice_h,
                      json={"decision": "accept", "scope": "campaign"}).status_code == 200
    # Un appel coûte 20 000 × 0,10 + 2 000 × 0,50 = 0,003 $ (estimation réservée avant : moins de 0,001 $) ; plafond de
    # séance 0,0065 $ : deux appels, alerte à 92 %, puis le troisième est refusé avant l'envoi.
    alice.put("/api/v1/me/ai-limits", headers=alice_h, json={"session_usd": 0.0065, "month_usd": 20})
    assert say().content == "La brume se lève." and keys == ["Bearer " + KEY]
    usage = alice.get("/api/v1/me/ai-usage").json()
    (sitting,) = usage["games"][0]["sessions"]
    assert (sitting["calls"], sitting["input_tokens"], sitting["output_tokens"]) == (1, 20000, 2000)
    assert round(sitting["spent_usd"], 6) == 0.003 and usage["alerts"] == []
    say()
    usage = alice.get("/api/v1/me/ai-usage").json()
    assert [(a["scope"], a["threshold"]) for a in usage["alerts"]] == [("session", 80)]
    with pytest.raises(LLMUnavailable) as capped:
        say()
    assert capped.value.reason == "provider_session_cap" and len(keys) == 2
    # Ni l'hôte ni le salon ne voient un montant ; l'hôte n'a pas d'alerte.
    assert host.get("/api/v1/me/ai-usage").json()["games"] == [] and host.get("/api/v1/me/ai-requests").json()["alerts"] == 0
    lobby = host.get("/api/v1/games/" + ident).text
    assert "0.006" not in lobby and "spent" not in lobby
    # Retrait : refusé dès l'appel suivant.
    alice.put("/api/v1/me/ai-limits", headers=alice_h, json={"session_usd": 5, "month_usd": 20})
    asyncio.run(router.reset(sid))
    alice.post("/api/v1/me/ai-requests/" + consent, headers=alice_h, json={"decision": "withdraw"})
    with pytest.raises(LLMUnavailable) as withdrawn:
        say()
    assert withdrawn.value.reason == "ai_provider_not_accepted" and len(keys) == 2
    out = capfd.readouterr()
    assert KEY not in out.out + out.err and KEY not in json.dumps(alice.get("/api/v1/me/ai-usage").json())
    accounts.close()
