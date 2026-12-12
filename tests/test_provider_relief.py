"""Fournisseurs d'IA en production, lot 4 (CDC FIP-17 à FIP-20, FIP-23 ; §13, §14 critère 4) : plafond atteint, clé
refusée, crédit épuisé ou accord retiré, le MJ IA passe à la relève dans l'ordre de l'hôte et termine le tour en cours
avec elle ; la relève est annoncée à la table sans montant ; sans relève possible, la partie passe en MJ humain, sans
erreur technique. La relève reprend le même état (mêmes messages, même mémoire) ; elle est journalisée.

Le hub est simulé (httpx.MockTransport) ; la table aussi (fonction d'annonce) ; aucune vraie clé."""
import asyncio
import json
import time

from cryptography.fernet import Fernet
import httpx
import pytest
from sqlmodel import Session, select

from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.db import GameSession, make_engine
from rpg_gm_agents.errors import HandedOver, LLMUnavailable
from rpg_gm_agents.llm.budget import SessionBudgets
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.members import MEMBER_PRICES, HubProviders, MemberRouter, ProviderRelief
from rpg_gm_agents.llm.types import LLMResponse, Message, Usage
from rpg_gm_agents.table_dice import TableLink

TABLE = "11111111-1111-4111-8111-111111111111"
HUB_SESSION = "session/" + TABLE
MARC = "user/22222222-2222-4222-8222-222222222222"
LEA = "user/33333333-3333-4333-8333-333333333333"
PAUL = "user/44444444-4444-4444-8444-444444444444"
KEYS = {MARC: "sk-ant-api03-SECRET-marc-0001", LEA: "sk-or-v1-SECRET-lea-0002"}
AMOUNTS = ("usd", "cost", "spent", "price", "eur", "cap_", "limit")


class Tokens:
    async def token(self, audience, scopes, *, view="gm"):
        return "service-token"


class ChainHub:
    """Hub simulé avec une chaîne de relève : un plafond, un accord et une clé par membre."""

    def __init__(self, cipher, chain):
        self.cipher, self.chain = cipher, chain
        self.caps = {item["user_id"]: 10.0 for item in chain}
        self.accepted = {item["user_id"]: True for item in chain}
        self.keys = dict(KEYS)
        self.spent, self.requests = {}, []

    def __call__(self, request):
        body = json.loads(request.content)
        path = request.url.path.rsplit("/", 1)[1]
        self.requests.append((path, body))
        if path == "selection":
            return httpx.Response(200, json={
                "session_id": body["session_id"], "campaign_id": "campaign/x", "configured": True, "state": "running",
                "mode": self.chain[0]["mode"], "model": self.chain[0]["model"],
                "chain": [{**item, "usable": self.accepted[item["user_id"]]} for item in self.chain]})
        if path == "credential":
            user = body["user_id"]
            if not self.accepted[user]:
                return httpx.Response(403, json={"error": {"code": "forbidden", "details": []}})
            if user not in self.keys:
                return httpx.Response(404, json={"error": {"code": "not_found", "details": []}})
            if self.spent.get(user, 0) + body["estimate_usd"] > self.caps[user]:
                return httpx.Response(409, json={"error": {"code": "conflict",
                                                           "details": [{"code": "provider_session_cap"}]}})
            self.spent[user] = self.spent.get(user, 0) + body["estimate_usd"]
            return httpx.Response(200, json={"user_id": user, "kind": body["kind"], "last4": "0000",
                                             "ciphertext": self.cipher.encrypt(self.keys[user].encode()).decode(),
                                             "reservation": f"provider-use/{len(self.requests)}"})
        if path == "usage":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={})


class Providers:
    """Fournisseurs jetables : chaque appel note la clé utilisée et les messages reçus ; `fail` fait refuser une clé."""

    def __init__(self):
        self.calls, self.fail = [], {}

    def factory(self, kind, key, settings, http):
        outer = self

        class Provider:
            name = "openrouter" if kind == "openrouter" else "anthropic"

            async def complete(self, request):
                outer.calls.append((key, request))
                if key in outer.fail:
                    raise LLMUnavailable("refused", reason=outer.fail[key])
                return LLMResponse(content=f"Réponse ({key[-4:]})", usage=Usage(1000, 100), model=request.model)

            async def aclose(self):
                pass
        return Provider()


class Table:
    """La table : reçoit les annonces de relève (outil MCP report_provider_relief côté rpg-table)."""

    def __init__(self):
        self.reports = []

    async def __call__(self, session_id, report):
        self.reports.append((session_id, report))


NAMES = {"claude-haiku-5-5": "Claude Haiku 5.5", "anthropic/claude-haiku-5.5": "Claude Haiku 5.5 (OpenRouter)"}


def entry(user, username, mode="claude_api", model="claude-haiku-5-5"):
    return {"user_id": user, "username": username, "mode": mode, "model": model, "model_name": NAMES.get(model)}


def setup(chain):
    engine = make_engine("sqlite://")
    cipher = Fernet(Fernet.generate_key())
    hub = ChainHub(cipher, chain)
    with Session(engine) as s:
        g = GameSession(campaign_ref="hub:campaign/x", universe_ref="codex:universe/x", edition_id="srd", owner_sub=MARC)
        s.add(g)
        s.commit()
        sid = g.id
        s.add(TableLink(session_id=sid, table_session_id=TABLE, campaign_ref=g.campaign_ref))
        s.commit()
    settings = Settings(provider="fake", models={"narrator": "server-model"},
                        prices={"server-model": MEMBER_PRICES["claude-haiku-5-5"]})
    providers, table = Providers(), Table()
    router = MemberRouter(engine, HubProviders("https://hub.test", Tokens(),
                                               http=httpx.AsyncClient(transport=httpx.MockTransport(hub))),
                          cipher, settings, members_only=True, factory=providers.factory, notify=table)
    llm = LLMClient(FakeProvider([]), settings)
    llm.router = router
    budgets = SessionBudgets()
    return engine, llm, hub, providers, table, lambda: budgets.get(sid, Limits(10**7, 10**8, 100.0, 1000.0), 0, 0).open_turn(), sid


async def turn_of(llm, budget, calls=2):
    """Un tour du MJ IA : plusieurs appels de modèle sur la même conversation (arbitre puis narrateur)."""
    out = []
    for i in range(calls):
        resp = await llm.complete("narrator", [Message("system", "Tu es le narrateur."),
                                               Message("user", f"Souvenir de campagne : le phare. Étape {i}.")], budget)
        out.append(resp.content)
    return out


def reliefs(engine, sid):
    with Session(engine) as s:
        return s.exec(select(ProviderRelief).where(ProviderRelief.session_id == sid).order_by(ProviderRelief.id)).all()


def no_amount(payload):
    text = json.dumps(payload).lower()
    return not any(word in text for word in AMOUNTS)


def test_cap_reached_mid_turn_the_turn_ends_with_the_relief_announced_without_amount():
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc"),
                                                          entry(LEA, "lea", "openrouter", "anthropic/claude-haiku-5.5")])
    budget = turn()
    first = asyncio.run(llm.complete("narrator", [Message("user", "J'ouvre la porte.")], budget))
    assert first.content.endswith("(0001)")
    hub.caps[MARC] = hub.spent[MARC]  # Marc atteint son plafond : l'appel suivant est refusé par le hub avant l'envoi
    started = time.monotonic()
    rest = asyncio.run(turn_of(llm, budget))
    # FIP-17 : le tour se termine, avec la clé de Léa, dans l'ordre de l'hôte ; bascule bien sous les 10 secondes.
    assert rest == ["Réponse (0002)", "Réponse (0002)"] and time.monotonic() - started < 10
    assert [key for key, _ in providers.calls] == [KEYS[MARC], KEYS[LEA], KEYS[LEA]]
    assert providers.calls[-1][1].model == "anthropic/claude-haiku-5.5"  # le modèle de la relève
    # FIP-18 : une seule annonce à la table, sans montant ; le nom du membre suivant, sa façon et son modèle.
    (session, report), = table.reports
    assert session == sid and report["reason"] == "cap"
    assert report["from_provider"] == {"member": "marc", "user_id": MARC, "provider": "claude_api",
                                       "model": "claude-haiku-5-5", "model_name": "Claude Haiku 5.5"}
    assert report["to_provider"] == {"member": "lea", "user_id": LEA, "provider": "openrouter",
                                     "model": "anthropic/claude-haiku-5.5", "model_name": "Claude Haiku 5.5 (OpenRouter)"}
    assert no_amount(report) and KEYS[LEA] not in json.dumps(report)
    # Journal de relève : partie, horodatage, raison, fournisseurs précédent et suivant ; jamais de montant.
    (row,) = reliefs(engine, sid)
    assert (row.reason, row.from_user, row.to_user, row.position) == ("cap", MARC, LEA, 1) and row.at is not None
    # Tour suivant : directement avec Léa, sans redemander la clé de Marc.
    asked = len([r for r in hub.requests if r[0] == "credential" and r[1]["user_id"] == MARC])
    asyncio.run(turn_of(llm, turn()))
    assert len([r for r in hub.requests if r[0] == "credential" and r[1]["user_id"] == MARC]) == asked
    # Une pause puis une reprise par l'hôte ne ramène pas la clé de Marc, déjà relevée.
    asyncio.run(llm.router.reset(sid))
    assert len(reliefs(engine, sid)) == 1


def test_without_any_relief_the_game_goes_to_the_human_gm_without_technical_error():
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc")])
    hub.caps[MARC] = 0.0
    with pytest.raises(HandedOver) as handed:
        asyncio.run(turn_of(llm, turn()))
    # FIP-19 : code stable que la table reconnaît (l'hôte reprend la main, les joueurs sont prévenus) ; pas d'erreur
    # technique : la raison d'origine reste pour le journal de l'hôte.
    assert handed.value.code == "ai_gm_handed_over" and handed.value.reason == "provider_session_cap"
    assert providers.calls == []
    (_, report), = table.reports
    assert report["to_provider"] is None and report["reason"] == "cap" and no_amount(report)
    (row,) = reliefs(engine, sid)
    assert row.to_user is None and row.position == -1
    # Les appels suivants ne redemandent rien au hub ni au membre ; l'annonce est rejouée à l'identique (même
    # opération) au cas où la table l'aurait manquée.
    before = len(hub.requests)
    with pytest.raises(HandedOver):
        asyncio.run(turn_of(llm, turn()))
    assert len(hub.requests) == before and len(reliefs(engine, sid)) == 1
    assert table.reports[-1][1]["operation_id"] == table.reports[0][1]["operation_id"]


def test_a_withdrawn_consent_hands_over_to_the_relief_at_the_next_call():
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc"), entry(LEA, "lea", "openrouter",
                                                                                     "anthropic/claude-haiku-5.5")])
    asyncio.run(turn_of(llm, turn(), calls=1))
    hub.accepted[MARC] = False  # FIP-14 : retrait ; la sélection en cache le croit encore utilisable
    assert asyncio.run(turn_of(llm, turn(), calls=1)) == ["Réponse (0002)"]
    assert table.reports[0][1]["reason"] == "withdrawn" and table.reports[0][1]["to_provider"]["member"] == "lea"


def test_a_refused_key_or_exhausted_credit_relieves_and_a_relief_not_usable_is_skipped():
    paul = entry(PAUL, "paul", "openrouter", "anthropic/claude-haiku-5.5")
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc"), paul,
                                                          entry(LEA, "lea", "openrouter", "anthropic/claude-haiku-5.5")])
    hub.accepted[PAUL] = False  # Paul n'a pas accepté : sauté
    providers.fail[KEYS[MARC]] = "llm_rejected"  # clé refusée ou crédit épuisé chez le fournisseur
    assert asyncio.run(turn_of(llm, turn(), calls=1)) == ["Réponse (0002)"]
    (_, report), = table.reports
    assert report["reason"] == "key_refused" and report["to_provider"]["member"] == "lea"
    assert [row.to_user for row in reliefs(engine, sid)] == [LEA]


def test_the_relief_takes_over_with_the_same_game_state():
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc"),
                                                          entry(LEA, "lea", "openrouter", "anthropic/claude-haiku-5.5")])
    providers.fail[KEYS[MARC]] = "llm_unavailable"
    asyncio.run(turn_of(llm, turn(), calls=1))
    # Panne passagère : un nouvel essai avec la même clé (Messages d'erreur guidés, ME-11), puis la relève.
    (marc, refused), (again, _), (lea, relieved) = providers.calls
    # FIP-20 : mêmes consignes, même mémoire et même contexte transmis au fournisseur suivant.
    assert (marc, again, lea) == (KEYS[MARC], KEYS[MARC], KEYS[LEA]) and refused.messages == relieved.messages
    assert table.reports[0][1]["reason"] == "provider_error"


def test_a_relief_to_a_claude_subscription_hands_the_table_over_to_that_members_claude():
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc"),
                                                          entry(PAUL, "paul", "claude_subscription", None)])
    hub.caps[MARC] = 0.0
    with pytest.raises(HandedOver):
        asyncio.run(turn_of(llm, turn(), calls=1))
    (_, report), = table.reports
    assert report["to_provider"] == {"member": "paul", "user_id": PAUL, "provider": "claude_subscription", "model": None,
                                     "model_name": None}
    (row,) = reliefs(engine, sid)
    assert row.to_mode == "claude_subscription" and row.position == 1
    # La passerelle laisse le Claude de Paul mener la table que la relève lui a confiée, et lui seul.
    router = llm.router
    assert asyncio.run(router.gateway_allowed(TABLE, PAUL)) is True
    assert asyncio.run(router.gateway_allowed(TABLE, MARC)) is False
    asyncio.run(router.reset(sid))  # l'hôte relance le MJ IA interne : la relève de Paul ne vaut plus
    assert asyncio.run(router.gateway_allowed(TABLE, PAUL)) is False


def test_the_host_resuming_the_ai_gm_starts_again_from_the_chain():
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc")])
    hub.caps[MARC] = 0.0
    with pytest.raises(HandedOver):
        asyncio.run(turn_of(llm, turn(), calls=1))
    hub.caps[MARC] = 10.0  # Marc a relevé son plafond ; l'hôte relance le MJ IA depuis sa console
    asyncio.run(llm.router.reset(sid))
    assert asyncio.run(turn_of(llm, turn(), calls=1)) == ["Réponse (0001)"]
    assert reliefs(engine, sid)[-1].reason == "resumed" and reliefs(engine, sid)[-1].position == 0


def test_the_table_receives_the_relief_on_its_own_session_through_mcp():
    from rpg_gm_agents.mcp_clients.backend import ToolResult
    from rpg_gm_agents.table_dice import TableDice

    class Backend:
        calls = []

        async def call(self, tool, arguments, *, token, request_id):
            self.calls.append((tool, arguments))
            return ToolResult(True, {"applied": True})

    class TableTokens:
        async def token(self, audience, scopes, *, view="gm"):
            assert audience == "rpg-table" and "table:write" in scopes
            return "table-token"
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc")])
    dice = TableDice(engine, Settings(provider="fake"), TableTokens(), backend=Backend())
    report = {"operation_id": "op", "reason": "cap", "at": "2026-12-06T00:00:00+00:00", "from_provider": None, "to_provider": None}
    assert asyncio.run(dice.report_relief(sid, report)) == {"applied": True}
    assert Backend.calls == [("report_provider_relief", {"session_id": TABLE, **report})]
    assert asyncio.run(dice.report_relief("unlinked", report)) is None


def test_a_turn_handed_over_ends_with_a_stable_code_the_table_recognises(tmp_path):
    """FIP-19 : sans relève, le tour se termine par une trame `error` au code `ai_gm_handed_over` (la table la montre
    comme « l'hôte reprend la main », jamais comme une erreur technique) ; la cause reste en détail pour l'hôte."""
    from tests.support.env import Env, parse_sse

    class Handed:
        resets = []

        async def route(self, session_id):
            raise HandedOver("provider_session_cap")

        async def reset(self, session_id):
            self.resets.append(session_id)
    e = Env(tmp_path)
    e.services.llm.router = Handed()
    sid = e.create_session().json()["id"]
    events = parse_sse(e.turn(sid).text)
    assert [x["event"] for x in events] == ["turn.started", "error"]
    error = events[-1]["data"]["error"]
    assert error["code"] == "ai_gm_handed_over" and error["details"] == [{"code": "provider_session_cap"}]
    assert events[-1]["data"]["event_visibility"] == "all" and no_amount(error)
    # Un tour du MJ IA interne confié par la table fait repartir la chaîne (l'hôte ou la vigie le lui a rendu).
    assert Handed.resets == [sid]


def test_a_hub_outage_during_a_relief_never_hands_the_game_over():
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc"),
                                                          entry(LEA, "lea", "openrouter", "anthropic/claude-haiku-5.5")])
    hub.caps[MARC] = 0.0
    real = hub.__call__

    def down(request):
        if request.url.path.endswith("/selection") and any(p == "credential" for p, _ in hub.requests):
            return httpx.Response(503, json={})
        return real(request)
    llm.router.hub._http = httpx.AsyncClient(transport=httpx.MockTransport(down))
    with pytest.raises(LLMUnavailable) as refused:
        asyncio.run(turn_of(llm, turn(), calls=1))
    # Refus ordinaire, sans relève écrite ni annonce : la relève est retentée au prochain appel.
    assert not isinstance(refused.value, HandedOver) and refused.value.reason == "ai_provider_hub_unavailable"
    assert reliefs(engine, sid) == [] and table.reports == []
    llm.router.hub._http = httpx.AsyncClient(transport=httpx.MockTransport(hub))
    assert asyncio.run(turn_of(llm, turn(), calls=1)) == ["Réponse (0002)"]
