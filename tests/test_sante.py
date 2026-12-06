"""Point de santé enrichi, mesures des fournisseurs d'IA et journaux relevables (page santé, lot 1).

Contrat : rpg-platform `docs/conventions-inter-services.md`, « Point de santé enrichi et collecte ».
"""
import json
import logging
import re
import uuid

import pytest
from fastapi.testclient import TestClient

from rpg_gm_agents import sante
from rpg_gm_agents.api.app import create_app
from rpg_gm_agents.llm.client import LLMClient
from rpg_gm_agents.llm.fake import FakeProvider
from rpg_gm_agents.llm.budget import SessionBudget
from rpg_gm_agents.config import Limits, Settings
from rpg_gm_agents.errors import LLMUnavailable
from rpg_gm_agents.llm.types import Message
from rpg_gm_agents.logging_utils import RING, LogRing, log_event

TOKEN = "jeton-sante-de-test"
SENTINEL = "SENTINEL-sante-7f3a"
TS = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z")


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.delenv("RPG_VERSION", raising=False)
    monkeypatch.delenv("RPG_SANTE_TOKEN", raising=False)
    sante.AI_PROVIDERS.clear()
    yield
    sante.AI_PROVIDERS.clear()


def app_with(monkeypatch, **env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return create_app()


class CountingEngine:
    """Moteur réel enveloppé : compte les contrôles ; `fail` simule une base en panne avec un message sensible."""

    def __init__(self, engine, fail=False):
        self.engine, self.fail, self.connects = engine, fail, 0

    def connect(self):
        self.connects += 1
        if self.fail:
            raise RuntimeError(f"connection refused password={SENTINEL} /var/gm-agents/gm-agents.sqlite")
        return self.engine.connect()


# ---------- /healthz ----------

def test_body_shape_without_version(monkeypatch):
    with TestClient(app_with(monkeypatch)) as c:
        r = c.get("/healthz")
    body = r.json()
    assert r.status_code == 200
    assert set(body) == {"status", "service", "version", "started_at", "dependencies"}
    assert body["status"] == "ok" and body["service"] == "rpg-gm-agents" and body["version"] is None
    assert TS.fullmatch(body["started_at"])
    db = body["dependencies"]["database"]
    assert set(body["dependencies"]) == {"database"} and db["status"] == "ok" and isinstance(db["latency_ms"], int)


def test_version_from_env(monkeypatch):
    with TestClient(app_with(monkeypatch, RPG_VERSION="3f2c9ab")) as c:
        assert c.get("/healthz").json()["version"] == "3f2c9ab"
    with TestClient(app_with(monkeypatch, RPG_VERSION="  ")) as c:
        assert c.get("/healthz").json()["version"] is None


def test_database_down_is_degraded_without_error_text(monkeypatch):
    app = app_with(monkeypatch)
    app.state.services.engine = CountingEngine(app.state.services.engine, fail=True)
    with TestClient(app) as c:
        r = c.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "degraded"
    assert body["dependencies"]["database"]["status"] == "down"
    assert isinstance(body["dependencies"]["database"]["latency_ms"], int)
    assert SENTINEL not in r.text and "refused" not in r.text and "sqlite" not in r.text


def test_the_check_is_kept_ten_seconds(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(sante, "_clock", lambda: now[0])
    app = app_with(monkeypatch)
    engine = app.state.services.engine = CountingEngine(app.state.services.engine)
    with TestClient(app) as c:
        c.get("/healthz")
        now[0] += 9.0
        c.get("/healthz")
        assert engine.connects == 1
        now[0] += 1.5
        c.get("/healthz")
        assert engine.connects == 2


def test_docker_probe_and_host_limit_still_work(monkeypatch):
    with TestClient(app_with(monkeypatch), base_url="http://127.0.0.1") as c:
        assert c.get("/healthz", headers={"Host": "127.0.0.1:8000"}).status_code == 200
        assert c.get("/healthz", headers={"Host": "evil.example"}).status_code == 400
        assert c.get("/healthz/journaux", headers={"Host": "evil.example", "X-Sante-Token": TOKEN}).status_code == 400


# ---------- metrics ----------

@pytest.mark.parametrize("server,sent", [(None, None), (TOKEN, None), (TOKEN, "mauvais"), ("", ""), (TOKEN, "")])
def test_no_metrics_without_the_right_token(monkeypatch, server, sent):
    env = {} if server is None else {"RPG_SANTE_TOKEN": server}
    with TestClient(app_with(monkeypatch, **env)) as c:
        body = c.get("/healthz", headers={} if sent is None else {"X-Sante-Token": sent}).json()
    assert "metrics" not in body


def test_metrics_with_the_right_token(monkeypatch):
    with TestClient(app_with(monkeypatch, RPG_SANTE_TOKEN=TOKEN)) as c:
        body = c.get("/healthz", headers={"X-Sante-Token": TOKEN}).json()
    assert body["metrics"] == {"ai_providers": []}


def test_token_is_read_when_the_app_is_created(monkeypatch):
    app = app_with(monkeypatch, RPG_SANTE_TOKEN=TOKEN)
    monkeypatch.setenv("RPG_SANTE_TOKEN", "autre")
    with TestClient(app) as c:
        assert "metrics" in c.get("/healthz", headers={"X-Sante-Token": TOKEN}).json()


def fake_llm(script, session_id=None):
    s = Settings(provider="fake", limits=Limits())
    budget = SessionBudget(s.limits, session_id=session_id)
    return LLMClient(FakeProvider(script), s), budget


def test_ai_providers_count_calls_errors_by_role_and_game():
    import asyncio
    llm, budget = fake_llm([f"Bonjour {SENTINEL}", LLMUnavailable("down", reason="x"), "ok"], session_id="partie-1")
    msgs = [Message("user", f"prompt {SENTINEL}")]
    asyncio.run(llm.complete("narrator", msgs, budget.new_turn()))
    with pytest.raises(LLMUnavailable):
        asyncio.run(llm.complete("narrator", msgs, budget.new_turn()))
    asyncio.run(llm.complete("router", msgs, budget.new_turn()))
    rows = {(r["provider"], r["kind"], r["session_id"]): r for r in sante.AI_PROVIDERS.snapshot()}
    narrator = rows[("fake", "narrator", "partie-1")]
    assert {k: narrator[k] for k in ("calls", "errors", "slow", "relays")} == {"calls": 2, "errors": 1, "slow": 0,
                                                                                "relays": 0}
    assert TS.fullmatch(narrator["last_error_at"])
    router = rows[("fake", "router", "partie-1")]
    assert router["calls"] == 1 and router["errors"] == 0 and router["last_error_at"] is None


def test_slow_calls_are_counted(monkeypatch):
    import asyncio
    from rpg_gm_agents.llm import client as client_module
    monkeypatch.setattr(client_module, "SLOW_S", 0.02)  # seuil réduit (20 s en service)
    llm, budget = fake_llm(["lent", "vite"])
    llm.provider.delay = 0.05
    asyncio.run(llm.complete("arbiter", [Message("user", "u")], budget.new_turn()))
    llm.provider.delay = 0.0
    asyncio.run(llm.complete("arbiter", [Message("user", "u")], budget.new_turn()))
    row, = sante.AI_PROVIDERS.snapshot()
    assert row["calls"] == 2 and row["slow"] == 1 and row["session_id"] is None


def test_a_fallback_to_the_reactive_fake_counts_a_relay_on_the_failed_provider():
    from rpg_gm_agents.db import make_engine
    from tests.test_claude_guard import Wire, client, say
    engine = make_engine("sqlite://")
    llm = client(Wire((529, {"type": "error", "error": {"type": "overloaded_error", "message": "x"}})), engine)
    assert say(llm).model == "fake-reactive"
    assert say(llm).model == "fake-reactive"  # pause après la panne : relève sans nouvel appel
    rows = {r["provider"]: r for r in sante.AI_PROVIDERS.snapshot()}
    assert {k: rows["anthropic"][k] for k in ("calls", "errors", "relays")} == {"calls": 1, "errors": 1, "relays": 2}
    assert rows["fake"]["calls"] == 2 and rows["fake"]["relays"] == 0


def test_ai_providers_keep_at_most_200_lines():
    stats = sante.ProviderStats()
    for i in range(200):
        stats.record("openrouter", "narrator", f"partie-{i}", call=True)
    stats.record("openrouter", "narrator", "partie-0", error=True)  # mise à jour récente : reste
    for i in range(200, 205):
        stats.record("openrouter", "narrator", f"partie-{i}", call=True)
    rows = stats.snapshot()
    assert len(rows) == 200
    kept = {r["session_id"] for r in rows}
    assert "partie-0" in kept and "partie-204" in kept and not kept & {f"partie-{i}" for i in range(1, 6)}


def test_metrics_never_carry_keys_amounts_names_or_text(monkeypatch):
    import asyncio
    llm, budget = fake_llm([f"Réponse {SENTINEL}"], session_id="partie-1")
    asyncio.run(llm.complete("narrator", [Message("user", f"Je m'appelle {SENTINEL}")], budget.new_turn()))
    with TestClient(app_with(monkeypatch, RPG_SANTE_TOKEN=TOKEN)) as c:
        metrics = c.get("/healthz", headers={"X-Sante-Token": TOKEN}).json()["metrics"]
    assert set(metrics) == {"ai_providers"}
    row, = metrics["ai_providers"]
    assert set(row) == {"provider", "kind", "session_id", "calls", "errors", "slow", "relays", "last_error_at"}
    text = json.dumps(metrics).lower()
    assert SENTINEL.lower() not in text and TOKEN not in text
    assert not any(word in text for word in ("cost", "eur", "price", "token", "model", "prompt", "key"))


# ---------- /healthz/journaux ----------

def test_journaux_is_404_without_the_token(monkeypatch):
    with TestClient(app_with(monkeypatch, RPG_SANTE_TOKEN=TOKEN)) as c:
        unknown = c.get("/api/v1/nulle-part").json()
        for headers in ({}, {"X-Sante-Token": "mauvais"}):
            r = c.get("/healthz/journaux", params={"limit": "abc"}, headers=headers)
            assert r.status_code == 404 and r.json()["error"] == unknown["error"]
    with TestClient(app_with(monkeypatch, RPG_SANTE_TOKEN="")) as c:
        assert c.get("/healthz/journaux", headers={"X-Sante-Token": ""}).status_code == 404
    assert "/healthz/journaux" not in json.dumps(create_app().openapi())


def test_journaux_invalid_limit_is_the_service_422(monkeypatch):
    with TestClient(app_with(monkeypatch, RPG_SANTE_TOKEN=TOKEN)) as c:
        for bad in ("0", "5001", "abc"):
            r = c.get("/healthz/journaux", params={"limit": bad}, headers={"X-Sante-Token": TOKEN})
            assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error", bad


def journaux(c, **params):
    r = c.get("/healthz/journaux", params=params, headers={"X-Sante-Token": TOKEN})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    body = json.loads(r.text)  # corps assemblé par concaténation : du JSON valide, `seq` sur chaque ligne
    assert set(body) == {"instance", "next", "lost", "lines"}
    assert all(isinstance(line, dict) and isinstance(line["seq"], int) for line in body["lines"])
    return body


# Le curseur de départ se lit avec `limit=5000` (taille de l'anneau) : l'anneau garde aussi les lignes des tests
# précédents, et `after=0` avec la limite par défaut s'arrêterait aux 1 000 plus anciennes.


def test_the_request_line_is_collected_after_the_request(monkeypatch):
    with TestClient(app_with(monkeypatch, RPG_SANTE_TOKEN=TOKEN)) as c:
        start = journaux(c, after=0, limit=5000)["next"]
        rid = c.get("/api/v1/nulle-part").headers["X-Request-ID"]
        out = journaux(c, after=start)
    uuid.UUID(out["instance"])
    mine = [l for l in out["lines"] if l.get("request_id") == rid]
    assert len(mine) == 1 and mine[0]["event"] == "http.request" and mine[0]["status"] == 404
    assert mine[0]["service"] == "rpg-gm-agents" and isinstance(mine[0]["seq"], int)
    assert out["next"] == out["lines"][-1]["seq"] and out["lost"] == 0


def test_after_returns_only_newer_lines(monkeypatch):
    with TestClient(app_with(monkeypatch, RPG_SANTE_TOKEN=TOKEN)) as c:
        start = journaux(c, after=0, limit=5000)["next"]
        c.get("/api/v1/nulle-part")
        c.get("/api/v1/nulle-part")
        first = journaux(c, after=start, limit=1)
        assert len(first["lines"]) == 1 and first["next"] == first["lines"][0]["seq"] > start
        rest = journaux(c, after=first["next"])
        assert all(l["seq"] > first["next"] for l in rest["lines"]) and rest["lines"]
        idle = journaux(c, after=rest["next"])
        assert idle["lines"] == [] and idle["next"] == rest["next"]


def test_healthz_requests_are_not_kept(monkeypatch):
    with TestClient(app_with(monkeypatch, RPG_SANTE_TOKEN=TOKEN)) as c:
        start = journaux(c, after=0, limit=5000)["next"]
        c.get("/healthz")
        c.get("/healthz", headers={"X-Sante-Token": TOKEN})
        journaux(c, after=start)
        out = journaux(c, after=start)
    assert not [l for l in out["lines"] if str(l.get("route", "")).startswith("/healthz")]


def test_a_secret_sent_in_a_request_never_reaches_the_collected_lines(monkeypatch):
    with TestClient(app_with(monkeypatch, RPG_SANTE_TOKEN=TOKEN)) as c:
        start = journaux(c, after=0, limit=5000)["next"]
        c.get(f"/api/v1/nulle-part?token={SENTINEL}", headers={"Authorization": f"Bearer {SENTINEL}",
                                                               "Cookie": f"s={SENTINEL}"})
        c.post("/api/v1/sessions", json={"secret": SENTINEL}, headers={"Authorization": f"Bearer {SENTINEL}"})
        out = journaux(c, after=start)
    assert out["lines"] and SENTINEL not in json.dumps(out)


def test_amounts_stay_out_of_the_collected_lines():
    """CDC : jamais de montant dans ce que relève le collecteur ; la sortie standard du service garde la ligne entière."""
    start = json.loads(RING.read("i", 0, 5000))["next"]
    log_event("llm.budget.alert", logging.WARNING, scope="month", unit="eur", spent=40.12, limit=50.0)
    log_event("budget.exceeded", reason="session", spent=7.5, limit=5.0, cost_eur=0.3, tokens_in=12)
    lines = json.loads(RING.read("i", start, 5000))["lines"]
    assert [l["event"] for l in lines] == ["llm.budget.alert", "budget.exceeded"]
    assert lines[0]["scope"] == "month" and lines[1]["reason"] == "session" and lines[1]["tokens_in"] == 12
    text = json.dumps(lines)
    assert not {"spent", "limit", "cost_eur"} & {k for l in lines for k in l}
    assert "40.12" not in text and "50.0" not in text and "7.5" not in text and "0.3" not in text

def test_ring_counts_lost_lines():
    ring = LogRing(size=3)
    for i in range(5):
        ring.add(json.dumps({"event": "e", "i": i}))
    out = json.loads(ring.read("i-1", 0, 10))
    assert [l["seq"] for l in out["lines"]] == [3, 4, 5] and out["lost"] == 2 and out["next"] == 5
    assert out["lines"][0] == {"seq": 3, "event": "e", "i": 2}  # ligne gardée intacte, `seq` ajouté
    out = json.loads(ring.read("i-1", 3, 10))
    assert [l["seq"] for l in out["lines"]] == [4, 5] and out["lost"] == 0
    assert json.loads(ring.read("i-1", 5, 10)) == {"instance": "i-1", "next": 5, "lost": 0, "lines": []}
