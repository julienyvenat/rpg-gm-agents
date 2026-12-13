"""Messages d'erreur guidés, lot 1 (CDC ME-11, §13) : le MJ IA muet ne bloque jamais la partie. Pendant un tour, un
appel lent est signalé à la table (`provider.waiting`, « Le narrateur reprend son souffle… ») ; un fournisseur muet ou en
panne a droit à un nouvel essai automatique (`provider.retrying`), puis passe à la relève, puis au MJ humain. L'hôte peut
aussi demander la relève d'un clic (`POST /sessions/{id}/provider-relief`). Aucun détail technique dans ces signaux."""
import asyncio
import dataclasses
import json
import uuid

import pytest

from rpg_gm_agents.errors import HandedOver, LLMUnavailable
from rpg_gm_agents.llm.client import TurnSignals, provider_signal
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.types import Message
from tests.support.env import Env, action_script, parse_sse
from tests.test_provider_relief import KEYS, LEA, MARC, entry, reliefs, setup, turn_of

QUICK = {"waiting_s": 0.05, "silence_s": 0.3}


class Silent(FakeProvider):
    """Fournisseur qui ne répond pas à ses `hangs` premiers appels (réseau coupé, fournisseur figé)."""

    def __init__(self, script=None, hangs=1):
        super().__init__(script)
        self.hangs = hangs

    async def complete(self, request):
        if self.hangs:
            self.hangs -= 1
            self.requests.append(request)
            await asyncio.sleep(30)
        return await super().complete(request)


def test_a_silent_provider_is_announced_then_retried_and_the_turn_goes_on(tmp_path):
    provider = Silent()
    e = Env(tmp_path, provider=provider, settings_over=QUICK)
    provider.push(*action_script(e.pc))
    sid = e.create_session().json()["id"]
    events = parse_sse(e.turn(sid).text)
    names = [x["event"] for x in events]
    # Attente signalée, puis nouvel essai du même appel (mêmes messages), puis la suite normale du tour.
    assert names.index("provider.waiting") < names.index("provider.retrying") < names.index("narration")
    assert names[-1] == "turn.completed"
    assert provider.requests[0].messages == provider.requests[1].messages
    # Signaux publics, sans détail : ni fournisseur, ni raison, ni durée (ME-3, ME-4).
    for x in events:
        if x["event"].startswith("provider."):
            assert x["data"]["event_visibility"] == "all"
            assert set(x["data"]) == {"turn_id", "seq", "event_visibility"}


def test_a_provider_still_silent_after_the_retry_ends_the_turn_cleanly(tmp_path):
    provider = Silent(hangs=2)
    e = Env(tmp_path, provider=provider, settings_over=QUICK)
    sid = e.create_session().json()["id"]
    events = parse_sse(e.turn(sid).text)
    assert [x["event"] for x in events] == ["turn.started", "provider.waiting", "provider.retrying", "provider.waiting",
                                            "error"]
    assert events[-1]["data"]["error"]["code"] == "service_unavailable"


def test_without_a_turn_a_long_call_is_never_cut():
    """Préparation, architecte… : hors tour, personne n'écoute les signaux et aucun appel n'est coupé."""
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc")])
    llm.settings = dataclasses.replace(llm.settings, **QUICK)
    slow = providers.factory

    def factory(kind, key, settings, http):
        inner = slow(kind, key, settings, http)
        real = inner.complete

        async def complete(request):
            await asyncio.sleep(0.5)
            return await real(request)
        inner.complete = complete
        return inner
    llm.router.factory = factory
    assert asyncio.run(turn_of(llm, turn(), calls=1)) == ["Réponse (0001)"]
    assert table.reports == []


def signals_of(coro):
    seen = []

    async def run():
        token = provider_signal.set(TurnSignals(seen.append))
        try:
            return await coro()
        finally:
            provider_signal.reset(token)
    return asyncio.run(run()), seen


def test_a_transient_failure_is_retried_on_the_same_key_before_any_relief():
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc"),
                                                          entry(LEA, "lea", "openrouter", "anthropic/claude-haiku-5.5")])
    failures = [LLMUnavailable("down")]
    real = providers.factory

    def factory(kind, key, settings, http):
        inner = real(kind, key, settings, http)
        call = inner.complete

        async def complete(request):
            if failures:
                providers.calls.append((key, request))
                raise failures.pop()
            return await call(request)
        inner.complete = complete
        return inner
    llm.router.factory = factory
    budget = turn()
    out, seen = signals_of(lambda: turn_of(llm, budget, calls=1))
    assert out == ["Réponse (0001)"] and seen == ["provider.retrying"]
    assert [key for key, _ in providers.calls] == [KEYS[MARC], KEYS[MARC]] and reliefs(engine, sid) == []


def test_silent_then_silent_again_goes_to_the_relief_then_to_the_human_gm():
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc"),
                                                          entry(LEA, "lea", "openrouter", "anthropic/claude-haiku-5.5")])
    llm.settings = dataclasses.replace(llm.settings, **QUICK)
    real = providers.factory
    silent = {KEYS[MARC]}

    def factory(kind, key, settings, http):
        inner = real(kind, key, settings, http)
        call = inner.complete

        async def complete(request):
            if key in silent:
                providers.calls.append((key, request))
                await asyncio.sleep(30)
            return await call(request)
        inner.complete = complete
        return inner
    llm.router.factory = factory
    out, seen = signals_of(lambda: turn_of(llm, turn(), calls=1))
    # Attente, nouvel essai, attente, puis relève vers Léa (annoncée à la table par l'annonce de relève existante).
    assert out == ["Réponse (0002)"] and seen == ["provider.waiting", "provider.retrying", "provider.waiting"]
    assert [key for key, _ in providers.calls] == [KEYS[MARC], KEYS[MARC], KEYS[LEA]]
    (_, report), = table.reports
    assert report["reason"] == "provider_error" and report["to_provider"]["member"] == "lea"
    # Léa se tait à son tour : plus de relève, la partie passe au MJ humain (code stable, sans erreur technique).
    silent.add(KEYS[LEA])
    with pytest.raises(HandedOver):
        signals_of(lambda: turn_of(llm, turn(), calls=1))
    assert table.reports[-1][1]["to_provider"] is None and reliefs(engine, sid)[-1].position == -1


def test_the_host_asks_for_the_relief_in_one_click():
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc"),
                                                          entry(LEA, "lea", "openrouter", "anthropic/claude-haiku-5.5")])
    router = llm.router
    assert asyncio.run(router.relieve_on_request(sid, "op-1")) == "key"
    (_, report), = table.reports
    assert report["reason"] == "host" and report["to_provider"]["member"] == "lea"
    # La même demande rejouée ne relève pas une seconde fois.
    assert asyncio.run(router.relieve_on_request(sid, "op-1")) == "key" and len(reliefs(engine, sid)) == 1
    assert asyncio.run(turn_of(llm, turn(), calls=1)) == ["Réponse (0002)"]
    # Plus de relève : la partie passe au MJ humain ; ensuite la demande ne change plus rien.
    assert asyncio.run(router.relieve_on_request(sid, "op-2")) == "human"
    assert table.reports[-1][1]["to_provider"] is None
    assert asyncio.run(router.relieve_on_request(sid, "op-3")) == "human" and len(reliefs(engine, sid)) == 2
    assert json.dumps([r for _, r in table.reports]).count(KEYS[LEA]) == 0


def test_a_game_without_a_members_chain_has_no_relief_to_ask_for():
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc")])

    async def server_provider(session_id):
        return None  # partie sans choix de l'hôte : le fournisseur du serveur, sans chaîne de relève
    llm.router.route = server_provider
    assert asyncio.run(llm.router.relieve_on_request(sid, "op-1")) is None and table.reports == []


def test_the_host_relief_route_is_for_the_campaign_gm_through_the_table(tmp_path):
    class Router:
        asked = []

        async def relieve_on_request(self, session_id, operation_id):
            self.asked.append((session_id, operation_id))
            return "key"

        async def reset(self, session_id):
            pass
    e = Env(tmp_path)
    e.services.llm.router = Router()
    sid = e.create_session().json()["id"]
    op = "8f1c2a8e-7b0e-4c1e-9d3a-111111111111"
    r = e.client.post(f"/api/v1/sessions/{sid}/provider-relief", json={"operation_id": op}, headers=e.h("ana"))
    assert r.status_code == 403
    r = e.client.post(f"/api/v1/sessions/{sid}/provider-relief", json={"operation_id": op}, headers=e.h())
    assert r.status_code == 200 and r.json() == {"outcome": "key"} and Router.asked == [(sid, op)]
    Router.relieve_on_request = lambda self, s, o: asyncio.sleep(0, None)
    r = e.client.post(f"/api/v1/sessions/{sid}/provider-relief", json={"operation_id": op}, headers=e.h())
    assert r.status_code == 409 and r.json()["error"]["details"] == [{"code": "relief_unavailable"}]


def test_the_linked_table_relays_the_host_relief_with_its_service_identity(tmp_path):
    """« Passer à la relève » de la console : la table liée appelle la route avec son jeton de service et l'identité
    déléguée de l'hôte (recette YVE-207 : la route manquait aux routes ouvertes à la table, 403)."""
    from sqlmodel import Session
    from rpg_gm_agents.table_bridge import Authority
    from rpg_gm_agents.table_dice import TableLink
    from tests.support.env import CAMPAIGN

    class Router:
        def __init__(self):
            self.asked = []

        async def relieve_on_request(self, session_id, operation_id):
            self.asked.append((session_id, operation_id))
            return "human"

        async def reset(self, session_id):
            pass
    e = Env(tmp_path)
    router = e.services.llm.router = Router()
    sid = e.create_session().json()["id"]
    with Session(e.services.engine) as db:
        db.add(TableLink(session_id=sid, table_session_id=str(uuid.uuid4()), campaign_ref=CAMPAIGN))
        db.commit()
    host = "user/" + str(uuid.uuid4())
    context = {"campaign_ref": CAMPAIGN, "universe_ref": "codex:universe/aria", "edition_id": "dnd5e-srd-5.2.1"}

    async def authorize(principal, table_id, subject_sub=None, **kwargs):
        assert kwargs.get("need_gm") is True and subject_sub == host
        return Authority(subject_sub, "gm", context, {}, "stamp", "")
    e.services.bridge.authorize = authorize
    e.services.bridge.verify_binding = lambda game, authority: None
    table = {"Authorization": "Bearer " + e.issuer.mint(sub="service/table", token_use="service", roles=["service"],
                                                        scope=["gm-agents:run"], campaigns={CAMPAIGN: "gm"})}
    op = str(uuid.uuid4())
    r = e.client.post(f"/api/v1/sessions/{sid}/provider-relief", json={"operation_id": op, "subject_sub": host},
                      headers=table)
    assert r.status_code == 200, r.text
    assert r.json() == {"outcome": "human"} and router.asked == [(sid, op)]


def test_a_silent_call_is_accounted_as_sent_and_the_end_of_the_turn_stops_the_watch():
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc")])
    llm.settings = dataclasses.replace(llm.settings, **QUICK)
    records = []
    llm.on_call = records.append
    real = providers.factory
    hangs = [1]

    def factory(kind, key, settings, http):
        inner = real(kind, key, settings, http)
        call = inner.complete

        async def complete(request):
            if hangs:
                hangs.pop()
                await asyncio.sleep(30)
            return await call(request)
        inner.complete = complete
        return inner
    llm.router.factory = factory
    signals = TurnSignals(lambda name: None)

    async def run(live):
        signals.live = live
        token = provider_signal.set(signals)
        try:
            return await turn_of(llm, turn(), calls=1)
        finally:
            provider_signal.reset(token)
    assert asyncio.run(run(True)) == ["Réponse (0001)"]
    # La requête abandonnée est partie : comptée comme un appel annulé (entrée estimée), jamais comme gratuite.
    cut = [r for r in records if r.failed]
    assert len(cut) == 1 and cut[0].cost_eur > 0
    # Tâche de fond née d'un tour fini (médias, mémoire) : plus surveillée, un appel lent n'est jamais coupé.
    hangs.append(1)
    llm.router.factory = real
    slow = real

    def patient(kind, key, settings, http):
        inner = slow(kind, key, settings, http)
        call = inner.complete

        async def complete(request):
            await asyncio.sleep(0.5)
            return await call(request)
        inner.complete = complete
        return inner
    llm.router.factory = patient
    assert asyncio.run(run(False)) == ["Réponse (0001)"]


def test_the_host_relief_never_skips_a_member_when_the_current_one_was_already_relieved():
    paul = entry("user/44444444-4444-4444-8444-444444444444", "paul", "openrouter", "anthropic/claude-haiku-5.5")
    engine, llm, hub, providers, table, turn, sid = setup([entry(MARC, "marc"),
                                                          entry(LEA, "lea", "openrouter", "anthropic/claude-haiku-5.5"), paul])
    hub.accepted[MARC] = False  # Marc a retiré son accord : la lecture de la route relève déjà vers Léa
    assert asyncio.run(llm.router.relieve_on_request(sid, "op-1")) == "key"
    assert [row.to_user for row in reliefs(engine, sid)] == [LEA]
