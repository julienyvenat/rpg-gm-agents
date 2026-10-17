"""Faiblesses de sécurité de l'ancienne copie (tâche rpg-kit 05), corrigées via rpg-kit.

Chaque test passe par une interface stable du service (build_services, Authenticator.principal, HubMembership.role,
HubTokenProvider.token, FileTokenProvider.token) ; le test des logs est dans test_api_conventions.py : il échouait sur l'ancien code.
"""
import asyncio
import json
import time
import uuid

import httpx
import jwt
import pytest
from starlette.requests import Request

from rpg_gm_agents.api.errors import request_id_var
from rpg_gm_agents.auth import HubMembership
from rpg_gm_agents.db import make_engine
from rpg_gm_agents.errors import ConfigError, Unauthorized, UpstreamUnavailable
from rpg_gm_agents.mcp_clients.tokens import FileTokenProvider, HubTokenProvider, StaticTokenProvider
from rpg_gm_agents.services import build_services
from tests.support.identity import TestIssuer

HUB = "https://hub.test"
JWKS_URL = HUB + "/.well-known/jwks.json"


def request(token: str) -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": [(b"authorization", f"Bearer {token}".encode())]})


@pytest.fixture
def clock(monkeypatch):
    """Horloge monotone décalable (le décalage s'applique aussi à la boucle asyncio, sans effet ici)."""
    real, offset = time.monotonic, [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: real() + offset[0])
    return offset


@pytest.fixture
def jwks_server(monkeypatch):
    """Toute connexion HTTP sortante sans transport explicite aboutit à ce faux serveur JWKS."""
    state = {"response": None, "hits": 0}

    def handler(req):
        state["hits"] += 1
        resp = state["response"]
        return resp() if callable(resp) else resp

    original = httpx.AsyncClient.__init__

    def init(self, *args, **kwargs):
        if kwargs.get("transport") is None:
            kwargs["transport"] = httpx.MockTransport(handler)
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)
    return state


def dev_services(**env):
    base = {"LLM_PROVIDER": "fake", "GM_AGENTS_ISSUER": HUB}
    base.update(env)
    return build_services(env=base, engine=make_engine("sqlite://"))


def ok_jwks(issuer: TestIssuer):
    return lambda: httpx.Response(200, json=issuer.jwks)


# ---------- JWKS : cache périmé pendant une panne (ancien auth.py:81-83) ----------
def test_stale_jwks_is_refused_after_ttl_even_during_an_outage(jwks_server, clock):
    issuer, stranger = TestIssuer(), TestIssuer()
    jwks_server["response"] = ok_jwks(issuer)
    svc = dev_services(GM_AGENTS_JWKS_URL=JWKS_URL)
    good, unknown_kid = issuer.mint(iss=HUB), stranger.mint(iss=HUB)

    async def go():
        assert (await svc.auth.principal(request(good))).sub == "user/mj"
        jwks_server["response"] = httpx.Response(500)  # panne de la source
        clock[0] = 295.0  # kid inconnu juste avant l'expiration : le rafraîchissement échoue
        with pytest.raises(Unauthorized):
            await svc.auth.principal(request(unknown_kid))
        clock[0] = 301.0  # TTL de 300 s dépassé, source toujours en panne : plus aucune clé utilisable
        with pytest.raises(Unauthorized):
            await svc.auth.principal(request(issuer.mint(iss=HUB)))

    asyncio.run(go())


def test_jwks_unavailable_is_an_authentication_refusal_not_a_503(jwks_server):
    # Contrat identity-v1 : « si aucune clé connue n'est disponible, refus de l'authentification » (401).
    issuer = TestIssuer()
    jwks_server["response"] = httpx.Response(503)
    svc = dev_services(GM_AGENTS_JWKS_URL=JWKS_URL)

    async def go():
        with pytest.raises(Unauthorized):
            await svc.auth.principal(request(issuer.mint(iss=HUB)))

    asyncio.run(go())


def test_empty_jwks_is_an_invalid_document_and_does_not_replace_the_cached_keys(jwks_server, clock):
    issuer, stranger = TestIssuer(), TestIssuer()
    jwks_server["response"] = ok_jwks(issuer)
    svc = dev_services(GM_AGENTS_JWKS_URL=JWKS_URL)

    async def go():
        await svc.auth.principal(request(issuer.mint(iss=HUB)))
        jwks_server["response"] = lambda: httpx.Response(200, json={"keys": []})
        clock[0] = 40.0  # kid inconnu : rafraîchissement autorisé, la source renvoie un JWKS vide
        with pytest.raises(Unauthorized):
            await svc.auth.principal(request(stranger.mint(iss=HUB)))
        clock[0] = 41.0  # le JWKS vide est refusé (1 à 8 clés) : les clés valides restent en cache jusqu'au TTL
        assert (await svc.auth.principal(request(issuer.mint(iss=HUB)))).sub == "user/mj"

    asyncio.run(go())


def test_empty_jwks_file_is_refused(tmp_path):
    issuer = TestIssuer()
    path = tmp_path / "jwks.json"
    path.write_text(json.dumps({"keys": []}))
    svc = dev_services(GM_AGENTS_JWKS_FILE=str(path))

    async def go():
        with pytest.raises(Unauthorized):
            await svc.auth.principal(request(issuer.mint(iss=HUB)))

    asyncio.run(go())


# ---------- JWKS : fichier hors dev, lecture bornée (anciens services.py:76-78, auth.py:88) ----------
PRODUCTION = {"GM_AGENTS_ENV": "production", "LLM_PROVIDER": "openai", "OPENAI_API_KEY": "k", "MODEL_ROUTER": "m",
              "GM_AGENTS_HUB_URL": HUB}


def test_jwks_file_is_refused_outside_development(tmp_path):
    path = TestIssuer().write_jwks(tmp_path / "jwks.json")
    assert build_services(env=PRODUCTION, engine=make_engine("sqlite://")).auth is not None  # témoin : démarre
    with pytest.raises(ConfigError) as e:
        build_services(env={**PRODUCTION, "GM_AGENTS_JWKS_FILE": path}, engine=make_engine("sqlite://"))
    assert e.value.reason == "jwks_file_forbidden"


def test_jwks_file_and_url_together_or_invalid_url_are_configuration_errors(tmp_path):
    path = TestIssuer().write_jwks(tmp_path / "jwks.json")
    with pytest.raises(ConfigError):
        dev_services(GM_AGENTS_JWKS_FILE=path, GM_AGENTS_JWKS_URL=JWKS_URL)
    with pytest.raises(ConfigError):
        dev_services(GM_AGENTS_JWKS_URL="http://evil.example/jwks")


def test_oversized_jwks_file_is_refused(tmp_path):
    issuer = TestIssuer()
    path = tmp_path / "jwks.json"
    path.write_text(json.dumps(issuer.jwks) + " " * 70_000)  # JSON valide, au-delà de 64 Kio
    svc = dev_services(GM_AGENTS_JWKS_FILE=str(path))

    async def go():
        with pytest.raises(Unauthorized):
            await svc.auth.principal(request(issuer.mint(iss=HUB)))

    asyncio.run(go())


def test_jwks_file_in_development_still_works(tmp_path):
    issuer = TestIssuer()
    svc = dev_services(GM_AGENTS_JWKS_FILE=issuer.write_jwks(tmp_path / "jwks.json"))
    assert asyncio.run(svc.auth.principal(request(issuer.mint(iss=HUB)))).sub == "user/mj"


# ---------- hub : réponses bornées et X-Request-ID (anciens auth.py:151, tokens.py:133) ----------
def membership(handler):
    return HubMembership(HUB, StaticTokenProvider({"rpg-hub": "HUBTOK"}), transport=httpx.MockTransport(handler))


def member_body(**over):
    body = {"subject": "user/ana", "campaign_ref": "campaign/demo", "active": True, "role": "player"}
    body.update(over)
    return body


def test_hub_membership_response_is_bounded():
    padded = json.dumps(member_body()) + " " * 20_000  # JSON valide de plus de 16 Kio
    with pytest.raises(UpstreamUnavailable):
        asyncio.run(membership(lambda r: httpx.Response(200, content=padded.encode())).role("user/ana", "campaign/demo"))


def test_hub_membership_forwards_the_request_id():
    seen = []

    def handler(r):
        seen.append(r.headers.get("x-request-id"))
        return httpx.Response(200, json=member_body())

    rid = str(uuid.uuid4())

    async def go():
        token = request_id_var.set(rid)
        try:
            assert await membership(handler).role("user/ana", "campaign/demo") == "player"
        finally:
            request_id_var.reset(token)
        await membership(handler).role("user/ana", "campaign/demo")  # hors requête : UUID neuf

    asyncio.run(go())
    assert seen[0] == rid and str(uuid.UUID(seen[1])) == seen[1] and seen[1] != rid


def test_hub_membership_exposes_the_hub_reason_and_keeps_token_provider_reasons(tmp_path):
    with pytest.raises(UpstreamUnavailable) as e:
        asyncio.run(membership(lambda r: httpx.Response(403, json={})).role("user/ana", "campaign/demo"))
    assert e.value.reason == "hub_forbidden"
    with pytest.raises(UpstreamUnavailable) as e:
        asyncio.run(membership(lambda r: httpx.Response(200, json=member_body(role=None))).role("user/ana", "campaign/demo"))
    assert e.value.reason == "invalid_response"
    d = tmp_path / "tok"
    d.mkdir(mode=0o700)
    (d / "rpg-hub.token").write_text("T")
    (d / "rpg-hub.token").chmod(0o644)
    m = HubMembership(HUB, FileTokenProvider(d), transport=httpx.MockTransport(lambda r: httpx.Response(200, json=member_body())))
    with pytest.raises(ConfigError) as e:
        asyncio.run(m.role("user/ana", "campaign/demo"))
    assert e.value.reason == "token_file_insecure"  # raison du fournisseur de jeton conservée


def test_hub_membership_requires_https_outside_development():
    with pytest.raises(ConfigError):
        HubMembership("http://hub.example", StaticTokenProvider({}))
    HubMembership("http://127.0.0.1:1", StaticTokenProvider({}), development=True)


def token_reply(**over):
    body = {"access_token": jwt.encode({"iss": HUB}, "k" * 32, algorithm="HS256"), "token_type": "Bearer", "expires_in": 300}
    body.update(over)
    return body


def hub_tokens(handler):
    return HubTokenProvider(HUB, "gm-agents", "s" * 43, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_hub_token_provider_response_is_bounded():
    padded = json.dumps(token_reply()) + " " * 20_000
    with pytest.raises(UpstreamUnavailable) as e:
        asyncio.run(hub_tokens(lambda r: httpx.Response(200, content=padded.encode())).token("rpg-rules", ["rules:read"]))
    assert e.value.reason == "hub_unavailable"
    with pytest.raises(UpstreamUnavailable):  # Content-Length annoncé trop grand : refus avant lecture
        asyncio.run(hub_tokens(lambda r: httpx.Response(200, content=b"{}", headers={"content-length": "99999"}))
                    .token("rpg-rules", ["rules:read"]))
    with pytest.raises(UpstreamUnavailable):  # réponse compressée : refusée (la borne porte sur ce qui est analysé)
        asyncio.run(hub_tokens(lambda r: httpx.Response(200, content=b"{}", headers={"content-encoding": "gzip"}))
                    .token("rpg-rules", ["rules:read"]))


def test_hub_token_provider_forwards_the_request_id():
    seen = []

    def handler(r):
        seen.append(r.headers.get("x-request-id"))
        return httpx.Response(200, json=token_reply())

    rid = str(uuid.uuid4())

    async def go():
        p = hub_tokens(handler)
        token = request_id_var.set(rid)
        try:
            await p.token("rpg-rules", ["rules:read"])
        finally:
            request_id_var.reset(token)
        await p.token("rpg-codex", ["codex:read"])

    asyncio.run(go())
    assert seen[0] == rid and str(uuid.UUID(seen[1])) == seen[1]


# ---------- fichiers de jeton via rpg_kit.secrets ----------
def test_file_token_provider_uses_strict_private_file_reading(tmp_path):
    d = tmp_path / "tok"
    d.mkdir()
    f = d / "rpg-rules.token"
    f.write_text("tok-1")
    f.chmod(0o600)
    p = FileTokenProvider(d)
    d.chmod(0o770)  # dossier modifiable par le groupe : refusé (l'ancien code ne refusait que « autres »)
    with pytest.raises(ConfigError) as e:
        asyncio.run(p.token("rpg-rules", ["rules:read"]))
    assert e.value.reason == "token_file_insecure"
    d.chmod(0o700)
    assert asyncio.run(p.token("rpg-rules", ["rules:read"])) == "tok-1"
    f.write_text("x" * 20_000)  # trop grand : refusé, jamais tronqué
    with pytest.raises(ConfigError) as e:
        asyncio.run(p.token("rpg-rules", ["rules:read"]))
    assert e.value.reason == "token_file_too_large"
    f.write_text("a b")  # espace interne : jeton invalide
    with pytest.raises(UpstreamUnavailable) as e:
        asyncio.run(p.token("rpg-rules", ["rules:read"]))
    assert e.value.reason == "token_file_invalid"
    f.write_text("")  # vide (rotation en cours) : indisponible, comme avant
    with pytest.raises(UpstreamUnavailable) as e:
        asyncio.run(p.token("rpg-rules", ["rules:read"]))
    assert e.value.reason in ("token_unavailable", "token_file_invalid")
    with pytest.raises(UpstreamUnavailable) as e:  # absent : indisponible, comme avant
        asyncio.run(p.token("rpg-codex", ["codex:read"]))
    assert e.value.reason == "token_unavailable"
