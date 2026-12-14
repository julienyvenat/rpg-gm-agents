"""Fournisseurs d'IA en production, lots 2 et 3 (CDC FIP-3, FIP-4, FIP-7, FIP-12, FIP-14, FIP-15 ; §13) : le MJ IA d'une
partie tourne avec la clé du membre désigné et accepté, déchiffrée au moment de l'appel ; jamais sans accord, retrait
pris en compte à l'appel suivant ; plafonds vérifiés au hub avant l'appel, coût rapproché après ; aucune clé en clair
dans les réponses ni les journaux ; aucun fournisseur par défaut en production ; faux fournisseur interdit en production.

Le hub est simulé (httpx.MockTransport) avec ses routes de service ; aucune vraie clé (CA-18)."""
import asyncio
import json
import logging

from cryptography.fernet import Fernet
import httpx
import pytest
from sqlmodel import Session, select

from rpg_gm_agents.claude_play import ClaudeTable, PlayContext, PlayRefused
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.costs import CostLedger
from rpg_gm_agents.db import GameSession, LLMCostRow, make_engine
from rpg_gm_agents.errors import BudgetExceeded, ConfigError, LLMUnavailable
from rpg_gm_agents.llm.budget import SessionBudgets
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.factory import make_provider
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.members import MARGIN, MEMBER_PRICES, HubProviders, MemberRouter, member_provider
from rpg_gm_agents.llm.types import LLMResponse, Message, Usage
from rpg_gm_agents.logging_utils import LOGGER_NAME
from rpg_gm_agents.table_dice import TableLink

KEY = "sk-or-v1-SECRET-member-key-Ab12"
CLAUDE_KEY = "sk-ant-api03-SECRET-member-key-Zz99"
TABLE = "11111111-1111-4111-8111-111111111111"
HUB_SESSION = "session/" + TABLE
ALICE = "user/22222222-2222-4222-8222-222222222222"
MODEL = "anthropic/claude-haiku-5.5"


@pytest.fixture
def logs():
    """Tous les enregistrements du journal de gm-agents, champs compris (le flux stderr dépend de l'ordre des tests)."""
    records = []

    class Recorder(logging.Handler):
        def emit(self, record):
            records.append(json.dumps(record.__dict__, default=str, ensure_ascii=False))
    handler, logger = Recorder(logging.DEBUG), logging.getLogger(LOGGER_NAME)
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield records
    logger.removeHandler(handler)
    logger.setLevel(level)


class Tokens:
    async def token(self, audience, scopes, *, view="gm"):
        assert (audience, list(scopes)) == ("rpg-hub", ["hub:membership"])
        return "service-token"


class FakeHub:
    """Routes de service du hub : sélection, texte chiffré avec réservation sous plafond, rapprochement."""

    def __init__(self, cipher, *, mode="openrouter", model=MODEL, key=KEY, configured=True):
        self.cipher, self.mode, self.model, self.key, self.configured = cipher, mode, model, key, configured
        self.accepted, self.cap = True, 10.0
        self.reserved, self.settled, self.requests = {}, {}, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer service-token" and "origin" not in request.headers
        body = json.loads(request.content)
        path = request.url.path.rsplit("/", 1)[1]
        self.requests.append((path, body))
        if path == "selection":
            if not self.configured:
                return httpx.Response(200, json={"session_id": body["session_id"], "campaign_id": "campaign/x",
                                                 "configured": False})
            return httpx.Response(200, json={
                "session_id": body["session_id"], "campaign_id": "campaign/x", "configured": True, "state": "running",
                "mode": self.mode, "model": self.model,
                "chain": [{"user_id": ALICE, "mode": self.mode, "model": self.model, "usable": self.accepted}]})
        if path == "credential":
            assert body["purpose"] == "game" and body["session_id"] == HUB_SESSION and body["user_id"] == ALICE
            if not self.accepted:
                return httpx.Response(403, json={"error": {"code": "forbidden", "details": []}})
            spent = sum(self.reserved.values()) + sum(self.settled.values())
            if spent + body["estimate_usd"] > self.cap:
                return httpx.Response(409, json={"error": {"code": "conflict",
                                                           "details": [{"code": "provider_session_cap"}]}})
            ident = f"provider-use/00000000-0000-4000-8000-{len(self.reserved) + len(self.settled):012d}"
            self.reserved[ident] = body["estimate_usd"]
            return httpx.Response(200, json={"user_id": ALICE, "kind": body["kind"], "last4": self.key[-4:],
                                             "ciphertext": self.cipher.encrypt(self.key.encode()).decode(),
                                             "reservation": ident})
        if path == "usage":
            self.reserved.pop(body["reservation"])
            self.settled[body["reservation"]] = body["cost_usd"]
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={})


class Member:
    """Le fournisseur du membre, construit par appel avec la clé déchiffrée."""

    def __init__(self, *items):
        self.items, self.keys, self.requests, self.closed = list(items), [], [], 0

    def factory(self, kind, key, settings, http):
        self.keys.append((kind, key))
        inner = FakeProvider([self.items.pop(0)] if self.items else [])
        outer = self

        class Provider:
            name = "openrouter" if kind == "openrouter" else "anthropic"

            async def complete(self, request):
                outer.requests.append(request)
                return await inner.complete(request)

            async def aclose(self):
                outer.closed += 1
        return Provider()


def answer(text="La porte grince.", usage=Usage(4000, 300)):
    return LLMResponse(content=text, usage=usage, model=MODEL)


def setup(hub=None, member=None, *, members_only=False, link=True, server=None, http=None):
    engine = make_engine("sqlite://")
    cipher = Fernet(Fernet.generate_key())
    hub = hub or FakeHub(cipher)
    hub.cipher = cipher
    with Session(engine) as s:
        g = GameSession(campaign_ref="hub:campaign/x", universe_ref="codex:universe/x", edition_id="srd", owner_sub=ALICE)
        s.add(g)
        s.commit()
        sid = g.id
        if link:
            s.add(TableLink(session_id=sid, table_session_id=TABLE, campaign_ref=g.campaign_ref))
            s.commit()
    settings = Settings(provider="fake", models={"narrator": "server-model", "router": "server-model"},
                        prices={"server-model": MEMBER_PRICES["claude-haiku-5-5"]})
    member = member or Member(answer())
    client = http or httpx.AsyncClient(transport=httpx.MockTransport(hub))
    router = MemberRouter(engine, HubProviders("https://hub.test", Tokens(), http=client), cipher, settings,
                          members_only=members_only, factory=member.factory)
    server = server or FakeProvider([])
    llm = LLMClient(server, settings)
    llm.router = router
    budgets = SessionBudgets()
    return engine, llm, hub, member, server, lambda: budgets.get(sid, Limits(10**7, 10**8, 100.0, 1000.0), 0, 0).open_turn(), sid


def say(llm, budget, text="J'ouvre la porte."):
    return asyncio.run(llm.complete("narrator", [Message("system", "Tu es le narrateur."), Message("user", text)], budget))


def test_the_game_runs_with_the_designated_members_key_and_its_cost_is_reconciled(caplog, capfd, logs):
    caplog.set_level(logging.DEBUG)
    engine, llm, hub, member, server, turn, _ = setup()
    llm.on_call = CostLedger(engine, "service")
    budget = turn()
    resp = say(llm, budget)
    assert resp.content == "La porte grince."
    # La clé déchiffrée du membre désigné, pour le modèle choisi par l'hôte ; jamais le fournisseur du serveur.
    assert member.keys == [("openrouter", KEY)] and member.requests[0].model == MODEL and server.requests == []
    assert member.closed == 0  # OpenRouter : client HTTP partagé du routeur, jamais fermé par un appel
    (path, ask), (_, reserve), (_, settle) = hub.requests
    assert (path, ask) == ("selection", {"session_id": HUB_SESSION})
    price = MEMBER_PRICES[MODEL]
    cost = (4000 * price.input + 300 * price.output) / 1_000_000
    # Plafonds vérifiés AVANT l'appel : l'estimation (pire cas de sortie, marge comprise) est réservée au hub.
    assert reserve["model"] == MODEL and reserve["kind"] == "openrouter"
    assert reserve["estimate_usd"] >= MARGIN * member.requests[0].max_tokens * price.output / 1_000_000 > 0
    # Le budget en euros de la plateforme n'est pas touché : l'argent est celui du membre ; les jetons restent comptés.
    assert budget.eur == 0 and budget.tokens == 4300
    assert settle == {"reservation": reserve and settle["reservation"], "input_tokens": 4000, "output_tokens": 300,
                      "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": round(cost, 6)}
    assert hub.reserved == {} and list(hub.settled.values()) == [round(cost, 6)]
    with Session(engine) as s:
        (row,) = s.exec(select(LLMCostRow)).all()
    # Ligne de suivi propre aux clés des membres : jamais comptée dans le crédit Claude API de la plateforme.
    assert row.provider == "member-openrouter" and row.model == MODEL
    out = capfd.readouterr()
    assert all(KEY not in text and KEY[-12:] not in text for text in (caplog.text, out.out, out.err, *logs))
    assert KEY not in json.dumps([body for _, body in hub.requests])


def test_no_key_is_used_without_accepted_consent_and_a_withdrawal_applies_at_the_next_call():
    engine, llm, hub, member, server, turn, sid = setup(member=Member(answer(), answer("Encore.")))
    hub.accepted = False
    with pytest.raises(LLMUnavailable) as refused:
        say(llm, turn())
    assert refused.value.reason == "ai_provider_not_accepted" and member.keys == [] and server.requests == []
    hub.accepted = True
    llm.router._cache.clear()
    asyncio.run(llm.router.reset(sid))  # sans relève, l'hôte avait repris la main (lot 4) ; il relance le MJ IA
    assert say(llm, turn()).content == "La porte grince."
    # Retrait (FIP-14) : la sélection encore en cache dit « utilisable », mais le hub refuse la clé à l'appel suivant.
    hub.accepted = False
    budget = turn()
    with pytest.raises(LLMUnavailable) as withdrawn:
        say(llm, budget)
    assert withdrawn.value.reason == "ai_provider_not_accepted" and len(member.keys) == 1
    assert budget.reserved_eur == 0 and budget.session.reserved_eur == 0  # réservation du tour libérée


def test_cap_reached_is_refused_before_the_call():
    engine, llm, hub, member, server, turn, _ = setup()
    hub.cap = 0.000001
    with pytest.raises(LLMUnavailable) as refused:
        say(llm, turn())
    assert refused.value.reason == "provider_session_cap"
    assert member.keys == [] and member.requests == [] and hub.reserved == {}


def test_a_failed_reconciliation_never_breaks_the_turn_and_the_estimate_stays_counted(caplog, logs):
    cipher = Fernet(Fernet.generate_key())
    hub = FakeHub(cipher)

    def handler(request):
        if request.url.path.endswith("/usage"):
            return httpx.Response(503, json={})
        return hub(request)
    caplog.set_level(logging.DEBUG)
    engine, llm, hub, member, server, turn, _ = setup(hub, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert say(llm, turn()).content == "La porte grince."
    assert len(hub.reserved) == 1 and hub.settled == {}
    assert any("llm.member.settle_failed" in r for r in logs)
    assert all(KEY not in r for r in logs) and KEY not in caplog.text


def test_a_provider_refusal_after_a_response_settles_its_billed_cost():
    rejected = LLMUnavailable("refused", reason="llm_rejected", response_received=True, response_usage=Usage(1000, 0))
    engine, llm, hub, member, server, turn, _ = setup(member=Member(rejected))
    with pytest.raises(LLMUnavailable):
        say(llm, turn())
    assert list(hub.settled.values()) == [round(1000 * MEMBER_PRICES[MODEL].input / 1_000_000, 6)]
    network = LLMUnavailable("down", reason="llm_unavailable")
    engine, llm, hub, member, server, turn, _ = setup(member=Member(network))
    with pytest.raises(LLMUnavailable):
        say(llm, turn())
    assert list(hub.settled.values()) == [0.0, 0.0]  # panne passagère : un nouvel essai (ME-11), rien de facturé


def test_a_claude_api_key_gets_a_client_of_its_own_closed_after_the_call():
    cipher = Fernet(Fernet.generate_key())
    engine, llm, hub, member, server, turn, _ = setup(FakeHub(cipher, mode="claude_api", model="claude-sonnet-5-5",
                                                              key=CLAUDE_KEY))
    say(llm, turn())
    assert member.keys == [("claude_api", CLAUDE_KEY)] and member.requests[0].model == "claude-sonnet-5-5"
    assert member.closed == 1 and llm.calls[-1].provider == "member-anthropic"


def test_platform_money_limits_never_stop_a_members_game_but_token_limits_do():
    cipher = Fernet(Fernet.generate_key())
    big = answer(usage=Usage(40_000, 5_000))  # Sonnet : 0,13 $, au-delà des 0,10 par tour du serveur
    engine, llm, hub, member, server, turn, sid = setup(FakeHub(cipher, mode="claude_api", model="claude-sonnet-5-5",
                                                                key=CLAUDE_KEY), Member(big))
    budget = SessionBudgets().get(sid, Limits(), 0, 0).open_turn()  # plafonds par défaut du serveur
    assert say(llm, budget).content == "La porte grince."
    assert budget.session.spent_eur == 0 and list(hub.settled.values()) == [0.13]
    assert llm.calls[-1].cost_eur == pytest.approx(0.13)
    tight = SessionBudgets().get(sid, Limits(max_tokens_per_turn=10), 0, 0).open_turn()
    with pytest.raises(BudgetExceeded):
        say(llm, tight)


def test_the_member_route_never_falls_back_to_the_fake_provider():
    engine, llm, hub, member, server, turn, _ = setup()
    llm.guard = object()  # un garde du crédit Claude API ne s'applique jamais à la clé d'un membre
    assert say(llm, turn()).content == "La porte grince." and llm.calls[-1].fallback == ""
    assert llm.calls[-1].provider == "member-openrouter"


def test_unknown_model_price_is_refused_before_anything_is_reserved():
    cipher = Fernet(Fernet.generate_key())
    engine, llm, hub, member, server, turn, _ = setup(FakeHub(cipher, model="openai/gpt-unknown"))
    with pytest.raises(BudgetExceeded):
        say(llm, turn())
    assert [p for p, _ in hub.requests] == ["selection"]


def test_without_host_choice_the_server_provider_answers_outside_production_only():
    cipher = Fernet(Fernet.generate_key())
    server = FakeProvider(["Le serveur répond."])
    engine, llm, hub, member, _, turn, _ = setup(FakeHub(cipher, configured=False), server=server)
    assert say(llm, turn()).content == "Le serveur répond." and member.keys == []
    # Production (hors préprod) : aucun fournisseur par défaut pour une partie (FIP-3).
    engine, llm, hub, member, _, turn, _ = setup(FakeHub(cipher, configured=False), members_only=True)
    with pytest.raises(LLMUnavailable) as refused:
        say(llm, turn())
    assert refused.value.reason == "no_ai_provider"
    engine, llm, hub, member, _, turn, _ = setup(members_only=True, link=False)
    with pytest.raises(LLMUnavailable) as unlinked:
        say(llm, turn())
    assert unlinked.value.reason == "no_ai_provider" and hub.requests == []


def test_subscription_games_are_played_through_the_gateway_only():
    cipher = Fernet(Fernet.generate_key())
    engine, llm, hub, member, server, turn, _ = setup(FakeHub(cipher, mode="claude_subscription", model=None))
    with pytest.raises(LLMUnavailable) as refused:
        say(llm, turn())
    assert refused.value.reason == "ai_provider_subscription" and member.keys == []
    router = llm.router
    table = ClaudeTable(None, None, router=router)

    async def tables(ctx):
        return [{"session_id": TABLE, "role": "principal"}]
    table.tables = tables
    ctx = PlayContext(ALICE, "hub:campaign/x", "fr", "req")
    assert asyncio.run(table.session(ctx)) == TABLE
    with pytest.raises(PlayRefused) as other:
        asyncio.run(table.session(PlayContext("user/33333333-3333-4333-8333-333333333333", "hub:campaign/x", "fr", "r")))
    assert other.value.reason == "ai_provider_not_accepted"
    hub.accepted = False
    router._cache.clear()
    table.sessions.clear()
    with pytest.raises(PlayRefused):
        asyncio.run(table.session(ctx))
    # Partie en clé d'un membre : la passerelle ne la mène pas.
    engine, llm, hub, *_ = setup()
    assert asyncio.run(llm.router.gateway_allowed(TABLE, ALICE)) is False


def test_openrouter_and_claude_are_called_with_the_member_key_only(caplog):
    caplog.set_level(logging.DEBUG)
    seen = []

    def openrouter(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"choices": [{"message": {"content": "Bonjour."}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 1200, "completion_tokens": 20}})
    http = httpx.AsyncClient(transport=httpx.MockTransport(openrouter))
    settings = Settings(provider="none")
    provider = member_provider("openrouter", KEY, settings, http)
    from rpg_gm_agents.llm.types import LLMRequest
    resp = asyncio.run(provider.complete(LLMRequest(model=MODEL, messages=[Message("user", "x")], max_tokens=50)))
    assert seen == ["Bearer " + KEY] and resp.usage.input_tokens == 1200 and repr(provider).find(KEY) < 0
    claude = member_provider("claude_api", CLAUDE_KEY, settings, None)
    assert claude.name == "anthropic" and CLAUDE_KEY not in repr(claude)
    asyncio.run(claude.aclose())
    assert KEY not in caplog.text and CLAUDE_KEY not in caplog.text


def test_production_has_no_default_provider_and_forbids_the_fake_one():
    base = {"GM_AGENTS_ENV": "production"}
    with pytest.raises(ConfigError) as fake:
        Settings.from_env({**base, "LLM_PROVIDER": "fake"})
    assert fake.value.reason == "fake_in_production"
    # FIP-3 : aucun fournisseur payé par la plateforme en production ; la préprod garde ses clés de test.
    for provider in ("openrouter", "openai", "gemini"):
        with pytest.raises(ConfigError) as server:
            Settings.from_env({**base, "LLM_PROVIDER": provider, f"{provider.upper()}_API_KEY": "k"})
        assert server.value.reason == "server_provider_in_production"
    assert Settings.from_env({**base, "LLM_PROVIDER": "openrouter", "GM_AGENTS_DEPLOYMENT": "preprod"}).provider == "openrouter"
    settings = Settings.from_env({**base, "LLM_PROVIDER": "none"})
    llm = LLMClient(make_provider(settings), settings)
    budget = SessionBudgets().get("s", Limits(), 0, 0).open_turn()
    with pytest.raises(LLMUnavailable) as none:
        asyncio.run(llm.complete("narrator", [Message("user", "x")], budget))
    assert none.value.reason == "no_ai_provider"


def test_services_wire_the_router_and_production_is_members_only(tmp_path, monkeypatch):
    from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
    from rpg_gm_agents.services import build_services
    folder = tmp_path / "keys"
    folder.mkdir(mode=0o700)
    path = folder / "master.key"
    path.write_bytes(Fernet.generate_key())
    path.chmod(0o600)
    env = {"GM_AGENTS_HUB_URL": "https://hub.test", "LLM_PROVIDER": "none", "GM_AGENTS_PROVIDER_KEY_FILE": str(path),
           "GM_AGENTS_JWKS_URL": "https://hub.test/.well-known/jwks.json"}
    for deployment, members_only in (("v1.2.0", True), ("preprod", False)):
        svc = build_services(env={**env, "GM_AGENTS_ENV": "production", "GM_AGENTS_DEPLOYMENT": deployment},
                             tokens=StaticTokenProvider({}, env="production"), engine=make_engine("sqlite://"))
        assert svc.llm.router.members_only is members_only and svc.llm.router.cipher is not None
        assert svc.llm.router.notify == svc.table.report_relief  # relève annoncée par la table (lot 4)
        assert "hub.test" not in repr(svc.llm.router)
    missing = build_services(env={**env, "GM_AGENTS_ENV": "dev", "GM_AGENTS_PROVIDER_KEY_FILE": str(folder / "absent.key")},
                             tokens=StaticTokenProvider({}, env="dev"), engine=make_engine("sqlite://"))
    assert missing.llm.router.cipher is None  # démarre ; les parties des membres sont refusées (provider_keys_disabled)
    bad = folder / "bad.key"
    bad.write_text("short")
    bad.chmod(0o600)
    with pytest.raises(ConfigError) as unusable:
        build_services(env={**env, "GM_AGENTS_ENV": "dev", "GM_AGENTS_PROVIDER_KEY_FILE": str(bad)},
                       tokens=StaticTokenProvider({}, env="dev"), engine=make_engine("sqlite://"))
    assert unusable.value.reason == "provider_key_file"
    dev = build_services(env={"LLM_PROVIDER": "fake", "GM_AGENTS_ENV": "dev"}, engine=make_engine("sqlite://"))
    assert dev.llm.router is None  # sans hub : fournisseur du serveur, comme avant
