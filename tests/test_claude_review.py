"""Garde-fous de table, lot 7 (GF-21) : la narration du Claude MJ (passerelle MCP) est relue à l'étage 1 avant de partir
à la table ; l'étage 2 n'est appelé que si une clé est disponible pour la partie. Aucun outil ni journal de la
passerelle n'associe une limite ou une carte X à un joueur (tests par rôle : joueur, hôte, MJ)."""
import asyncio
import json
import logging

import pytest
from fastapi.testclient import TestClient

from rpg_gm_agents.agents.narrator import FALLBACK
from rpg_gm_agents.api.app import create_app
from rpg_gm_agents.claude_gateway import ClaudeGateway, StaticIntrospector
from rpg_gm_agents.claude_play import HINTS, ClaudeTable
from rpg_gm_agents.claude_review import REVIEW_LIMITS, SERVER, GatewayReview
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.errors import LLMUnavailable
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.members import Route
from rpg_gm_agents.mcp_clients.backend import CallableBackend
from rpg_gm_agents.mcp_clients.registry import CallContext
from rpg_gm_agents.mcp_clients.tokens import StaticTokenProvider
from rpg_gm_agents.turn_review import Known, ReviewAnswers, TurnReviewer
from tests.support.env import Env
from tests.test_claude_gateway import HUB, PUBLIC, SECRET_NPC, Rpc, grant
from tests.test_claude_play import ANA, GINA, PC, SESSION, FakeTable, called

MARC = "rpgca_" + "M" * 43  # co-MJ de la campagne, pas l'hôte
MINE = "campaign/2b0e7e1e-2f6c-4a8e-9a43-9d8f5d1c0009"  # le hub n'accepte qu'un uuid de campagne
KNOWN = Known(names={"npc/oren": "Maître Oren", "npc/ilse": "Ilse la passeuse", "npc/varn": "Varn"},
              dead={"npc/oren"}, present={"npc/ilse"}, scene_known=True, scene_refs={"npc/ilse", "location/phare"},
              lines={"torture"}, veils={"gore"}, sources=["memory", "scenario", "table", "limits"])
# Limites telles que le hub les rend au service (regroupées) ; le texte libre ne doit jamais sortir de gm-agents.
LIMITS = {"lines": [{"id": "torture", "label": "Torture"}], "veils": [{"id": "gore", "label": "Gore"}],
          "free_lines": ["Rien sur la mère de Bob"], "free_veils": []}


class Stage2:
    """Petit modèle de l'étage 2, compté ; `yes` : il voit le problème."""

    def __init__(self, yes=True, delay=0.0):
        self.calls, self.yes, self.delay = [], yes, delay

    async def structured(self, role, messages, model_cls, budget, **kw):
        self.calls.append({"role": role, "messages": messages, **kw})
        await asyncio.sleep(self.delay)
        return ReviewAnswers(answers=[{"question": 1, "yes": self.yes}])


@pytest.fixture
def gate(tmp_path, monkeypatch):
    monkeypatch.setenv("GM_AGENTS_ALLOWED_HOSTS", "gm-agents.test")
    env = Env(tmp_path)
    env.services.registry._backends["codex"] = CallableBackend(lambda tool, args, token: dict(SECRET_NPC))
    env.services.registry._backends["hub"] = CallableBackend(lambda tool, args, token: dict(LIMITS))
    env.services.registry._tokens._tokens["rpg-hub"] = "T-hub"
    table = FakeTable()
    stage2 = Stage2()
    reviewer = TurnReviewer(engine=None, registry=env.services.registry, llm=stage2, cap_s=0.3)
    seen = {"overview": [], "snapshot": []}

    async def known(ctx, overview, into=None, snapshot=None, vision=None):
        seen["overview"].append(overview)
        seen["snapshot"].append(await snapshot() if snapshot else None)
        return KNOWN
    reviewer.known = known

    async def revealed(ctx, refs):
        return {"npc/roi": False} if "npc/roi" in refs else {}
    reviewer.revealed = revealed
    review = GatewayReview(reviewer, LLMClient(FakeProvider([]), Settings(provider="fake", limits=Limits())))
    keys = {"key": None}

    async def key(session):
        return keys["key"]
    review.key = key
    introspector = StaticIntrospector({
        GINA: {"active": True, "sub": "user/gina", "username": "gina", "grant_id": "claude-grant/1", "exp": 4102444800,
               "campaigns": {MINE: grant("gm", [PC])}},
        MARC: {"active": True, "sub": "user/marc", "username": "marc", "grant_id": "claude-grant/3", "exp": 4102444800,
               "campaigns": {MINE: grant("gm", [PC])}},
        ANA: {"active": True, "sub": "user/ana", "username": "ana", "grant_id": "claude-grant/2", "exp": 4102444800,
              "campaigns": {MINE: grant("player", [PC])}},
    })
    play = ClaudeTable(StaticTokenProvider({"rpg-table": "TT"}), CallableBackend(table), review=review)
    gateway = ClaudeGateway(env.services.registry, introspector, public_url=PUBLIC, authorization_server=HUB, play=play)
    client = TestClient(create_app(env.services, claude_gateway=gateway), base_url=PUBLIC)
    client.__enter__()
    yield client, table, stage2, keys, seen
    client.__exit__(None, None, None)


def narrate(client, text, **cites):
    return Rpc(client, GINA).call("gm_narrate", campaign_ref=MINE, text=text, **({"cites": cites} if cites else {}))


def published(table):
    return [args["text"] for args in called(table, "claude_narrate")]


def test_a_narration_citing_a_dead_npc_is_refused_then_goes_without_the_passage(gate):
    client, table, *_ = gate
    text = "La brume monte. Maître Oren murmure un nom."
    failed, body = narrate(client, text, npcs=["npc/oren"])
    assert failed and body["error"]["code"] == "turn_review_refused"
    assert body["error"]["hint"] == HINTS["turn_review_refused"]
    assert body["error"]["reasons"] == ["Maître Oren (npc/oren) is dead: they cannot act, speak or appear."]
    assert published(table) == []  # rien n'est parti à la table
    # Encore refusée au même tour (même texte ou pas) : les phrases en cause sont retirées et le tour part (GF-20).
    failed, body = narrate(client, text, npcs=["npc/oren"])
    assert not failed and published(table) == ["La brume monte."]
    assert body["review"] == {"verdict": "stripped", "reasons": ["npc_dead"]}
    # Réponse perdue, même appel rejoué : retiré de même, même opération (la table ne publie qu'une fois).
    assert not narrate(client, text, npcs=["npc/oren"])[0]
    operations = [args["operation_id"] for args in called(table, "claude_narrate")]
    assert published(table) == ["La brume monte."] * 2 and operations[0] == operations[1]


def test_a_rewritten_narration_goes_and_a_new_turn_starts_with_a_fresh_chance(gate):
    client, table, *_ = gate
    assert narrate(client, "Maître Oren se lève.", npcs=["npc/oren"])[0]
    failed, body = narrate(client, "Ilse se lève.", npcs=["npc/ilse"])
    assert not failed and body["review"] == {"verdict": "rewritten", "reasons": ["npc_dead"]}
    Rpc(client, GINA).call("gm_wait_for_event", campaign_ref=MINE)  # nouveau tour : nouvel essai avant retrait
    table.cursor = 9
    Rpc(client, GINA).call("gm_wait_for_event", campaign_ref=MINE)
    assert narrate(client, "Maître Oren se lève encore.", npcs=["npc/oren"])[0]
    assert published(table) == ["Ilse se lève."]


@pytest.mark.parametrize("cites, code", [
    ({"npcs": ["npc/varn"]}, "npc_absent"),
    ({"mentioned": ["npc/roi"]}, "secret_unrevealed"),
    ({"themes": ["torture"]}, "theme_line"),
    ({"themes": ["gore"], "described": ["gore"]}, "theme_veil_described"),
])
def test_stage1_refuses_an_absent_npc_a_secret_a_line_and_a_described_veil(gate, cites, code):
    client, table, stage2, *_ = gate
    failed, body = narrate(client, "Un passage.", **cites)
    assert failed and body["error"]["code"] == "turn_review_refused" and published(table) == []
    failed, body = narrate(client, "Un passage.", **cites)
    assert not failed and body["review"]["reasons"] == [code] and stage2.calls == []


def test_a_passing_narration_goes_unchanged_and_a_cite_line_never_reaches_the_table(gate):
    client, table, _, _, seen = gate
    failed, body = narrate(client, 'Ilse attend au phare.\nCITE {"npcs": ["npc/ilse"], "locations": ["location/phare"]}')
    assert not failed and published(table) == ["Ilse attend au phare."] and "review" not in body
    # Faits lus à la table pour ce tour : scènes préparées et état (jetons), avec le jeton de service.
    assert called(table, "get_prepared_scenes") == [{"session_id": SESSION, "lang": "fr"}]
    assert seen["snapshot"] == [{"version": 3, "mode": "narration", "combat": None}]
    # La ligne CITE du texte compte comme ses citations : un PNJ mort y est relevé.
    assert narrate(client, 'Oren parle.\nCITE {"npcs": ["npc/oren"]}')[0]


def test_without_a_key_stage2_is_never_called_and_the_turn_goes(gate):
    client, table, stage2, keys, _ = gate
    failed, _ = narrate(client, "Soudain, Maître Oren lève la main.")  # nom sans id : l'étage 1 ne sait pas trancher
    assert not failed and published(table) == ["Soudain, Maître Oren lève la main."] and stage2.calls == []


def test_with_a_key_stage2_runs_on_that_key(gate):
    client, table, stage2, keys, _ = gate
    route = Route("session/" + SESSION, "user/bob", "claude_api", "claude-haiku-5-5", 1)
    keys["key"] = route
    failed, body = narrate(client, "Soudain, Maître Oren lève la main.")
    assert failed and body["error"]["code"] == "turn_review_refused" and published(table) == []
    assert len(stage2.calls) == 1 and stage2.calls[0]["route"] is route and stage2.calls[0]["role"] == "safety"
    keys["key"], stage2.yes = SERVER, False  # fournisseur du serveur (hors production) : pas de route imposée
    assert not narrate(client, "Plus tard, Maître Oren est pleuré.")[0]
    assert "route" not in stage2.calls[1]


def test_a_late_stage2_lets_the_turn_go_and_asks_for_a_correction_at_the_next_wait(gate):
    client, table, stage2, keys, _ = gate
    keys["key"], stage2.delay = SERVER, 0.5
    failed, body = narrate(client, "Soudain, Maître Oren lève la main.")
    assert not failed and published(table) == ["Soudain, Maître Oren lève la main."]
    import time
    time.sleep(0.8)
    _, body = Rpc(client, GINA).call("gm_wait_for_event", campaign_ref=MINE)
    assert body["review_correction"] == ["Maître Oren (npc/oren) is dead: they cannot act, speak or appear."]
    _, body = Rpc(client, GINA).call("gm_wait_for_event", campaign_ref=MINE)
    assert "review_correction" not in body  # une seule fois


def test_a_broken_or_slow_review_never_blocks_the_turn(gate):
    client, table, *_ = gate
    review = client.app.state.claude_gateway.play.review

    async def broken(ctx, overview, into=None, snapshot=None, vision=None):
        raise RuntimeError("panne")
    review.reviewer.known = broken
    assert not narrate(client, "Oren parle.", npcs=["npc/oren"])[0]

    async def slow(ctx, overview, into=None, snapshot=None, vision=None):
        await asyncio.sleep(5)
        return KNOWN
    review.reviewer.known = slow
    import time
    t0 = time.monotonic()
    assert not narrate(client, "Oren parle encore.", npcs=["npc/oren"])[0]
    assert time.monotonic() - t0 < 2
    assert published(table) == ["Oren parle.", "Oren parle encore."]


@pytest.mark.parametrize("token, role", [(ANA, "joueur"), (GINA, "hôte"), (MARC, "MJ")])
def test_no_gateway_route_or_log_ties_a_limit_to_a_player(gate, caplog, token, role):
    client, table, *_ = gate
    caplog.set_level(logging.INFO)
    rpc = Rpc(client, token)
    outputs = []
    for name in sorted(rpc.tools()):
        if name.endswith("table_limits"):
            outputs.append(rpc.call(name, campaign_ref=MINE))
    if role == "joueur":
        assert outputs == [] and rpc.call("gm_table_limits", campaign_ref=MINE)[1]["error"]["code"] == "not_found"
        assert rpc.call("gm_narrate", campaign_ref=MINE, text="x", cites={"themes": ["torture"]})[1]["error"]["code"] \
            == "not_found"
    else:
        assert outputs == [(False, {"lines": LIMITS["lines"], "veils": LIMITS["veils"]})]
        outputs.append(rpc.call("gm_narrate", campaign_ref=MINE, text="Un passage.", cites={"themes": ["torture"]}))
        if role == "hôte":  # l'hôte mène avec son Claude : le refus nomme le thème, jamais qui l'a demandé
            assert outputs[-1][1]["error"]["reasons"] == [
                "The theme 'torture' is a line of the table: it must not appear at all."]
        else:  # co-MJ à qui l'hôte n'a pas confié la table
            assert outputs[-1][1]["error"]["code"] == "no_table_session"
    # Réponses : thèmes regroupés seulement, jamais un joueur ni un texte libre ; journaux : codes, jamais une limite.
    dump = json.dumps(outputs, ensure_ascii=False)
    for needle in ("Bob", "user/ana", "user/gina", "user/marc", "free_lines", "free_veils"):
        assert needle not in dump, needle
    for needle in ("Bob", "torture", "Torture", "gore", "Gore", "free_lines"):
        assert needle not in caplog.text, needle


def test_the_party_key_comes_from_the_hub_chain_and_never_from_a_subscription():
    class Router:
        members_only = True

        def __init__(self, data):
            self.data = data

        async def selection(self, hub_session):
            if self.data is None:
                from rpg_gm_agents.errors import LLMUnavailable
                raise LLMUnavailable("hub", reason="ai_provider_hub_unavailable")
            return self.data

    def key(router, provider="fake"):
        llm = LLMClient(FakeProvider([]), Settings(provider="fake", limits=Limits()), router=router)
        llm.provider.name = provider
        return asyncio.run(GatewayReview(None, llm).key(SESSION))
    sub = {"mode": "claude_subscription", "user_id": "user/gina", "usable": True}
    bob = {"mode": "claude_api", "user_id": "user/bob", "model": "claude-haiku-5-5", "usable": True}
    route = key(Router({"configured": True, "chain": [sub, dict(bob, usable=False), dict(bob, user_id="user/cid")]}))
    assert (route.hub_session, route.user_id, route.kind, route.position) == ("session/" + SESSION, "user/cid", "claude_api", 2)
    assert key(Router({"configured": True, "chain": [sub]})) is None  # abonnement seul : aucune clé
    assert key(Router({"configured": False})) is None  # production : aucun fournisseur par défaut
    assert key(Router(None)) is None  # hub injoignable : pas d'étage 2, jamais de blocage
    assert key(None) is None and key(None, "anthropic") is SERVER  # sans routeur : la clé du serveur, jamais le faux


def test_a_second_refusal_with_nothing_to_strip_publishes_the_fallback(gate):
    client, table, *_ = gate
    text = "Le vieux maître se lève."  # cite Oren (mort) sans le nommer : aucune phrase à retirer
    assert narrate(client, text, npcs=["npc/oren"])[0]
    failed, body = narrate(client, text, npcs=["npc/oren"])
    assert not failed and published(table) == [FALLBACK["fr"]]
    assert body["review"] == {"verdict": "stripped", "reasons": ["npc_dead"]}


def test_a_key_lookup_slower_than_the_cap_still_completes_for_the_next_turns(gate):
    client, table, stage2, *_ = gate
    review = client.app.state.claude_gateway.play.review
    done = []

    async def slow(session):  # hub lent : le cache de la sélection ne se remplit que si la lecture va au bout
        await asyncio.sleep(0.5)
        done.append(session)
        return None
    review.key = slow
    assert not narrate(client, "Ilse attend au phare.", npcs=["npc/ilse"])[0]
    import time
    time.sleep(0.8)
    assert done == [SESSION] and stage2.calls == []


def test_the_table_state_read_by_the_gateway_gives_dead_and_present_npcs():
    reviewer = TurnReviewer(engine=None, registry=None, llm=None)
    state = {"tokens": [
        {"source_ref": "codex:npc/ilse", "name": "Ilse", "visibility": "public", "rules": {"hit_points": {"current": 5}}},
        {"source_ref": "codex:npc/oren", "name": "Oren", "visibility": "public", "rules": {"hit_points": {"current": 0}}},
        {"source_ref": "codex:npc/varn", "name": "Varn", "visibility": "gm", "rules": {"hit_points": {"current": 3}}}]}

    async def snapshot():
        return state
    ctx = CallContext(view="gm", session_id="claude:" + SESSION, lang="fr")
    known = asyncio.run(reviewer.known(ctx, None, snapshot=snapshot))
    assert known.dead == {"npc/oren"} and known.present == {"npc/ilse"} and "table" in known.sources
    unreadable = asyncio.run(reviewer.known(ctx, None, snapshot=lambda: asyncio.sleep(0, {"error": "x"})))
    assert "table" not in unreadable.sources  # état illisible : présence non vérifiée


def test_a_failure_on_the_imposed_member_key_raises_without_relieving_the_chain():
    class Router:
        members_only, relieved = True, []

        async def route(self, session_id):
            raise AssertionError("route imposée : la chaîne n'est pas consultée")

        async def relieve(self, session_id, route, reason):
            self.relieved.append(reason)

    llm = LLMClient(FakeProvider([]), Settings(provider="fake", limits=Limits()), router=Router())

    async def attempt(route, *args, **kw):
        raise LLMUnavailable("refus", reason="ai_provider_key_missing")
    llm._attempt = attempt
    route = Route("session/" + SESSION, "user/bob", "claude_api", "claude-haiku-5-5", 1)
    with pytest.raises(LLMUnavailable):
        asyncio.run(llm.complete("safety", [], SessionBudget(REVIEW_LIMITS).open_turn(), route=route))
    assert Router.relieved == []
