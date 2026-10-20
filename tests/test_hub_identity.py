"""Intégration avec le VRAI issuer rpg-hub (processus séparé, venv du hub). Ignoré si le hub est absent."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from rpg_gm_agents.errors import UpstreamUnavailable
from rpg_gm_agents.mcp_clients.tokens import HubTokenProvider
from rpg_kit.identity import InvalidIdentity, verify_token

HUB_SRC = Path(__file__).resolve().parents[2] / "rpg-hub"
pytestmark = pytest.mark.skipif(not (HUB_SRC / "rpg_hub").exists(), reason="sources de rpg-hub introuvables")


def run(c):
    return asyncio.run(c)


@pytest.fixture(scope="module")
def hub(tmp_path_factory):
    data = tmp_path_factory.mktemp("hub")
    # Le hub tourne avec l'interpréteur de ce venv ; ses dépendances manquantes vont dans un dossier temporaire.
    env = dict(os.environ)
    extra = tmp_path_factory.mktemp("hubdeps")
    r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--target", str(extra),
                        "argon2-cffi", "alembic", "psycopg[binary]"], capture_output=True)
    if r.returncode != 0:
        pytest.skip("dépendances du hub indisponibles (réseau ?)")
    env["PYTHONPATH"] = os.pathsep.join([str(HUB_SRC), str(extra)])
    proc = subprocess.Popen([sys.executable, str(Path(__file__).parent / "support" / "hub_harness.py"), str(data)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=str(data), env=env)
    line = proc.stdout.readline()
    if not line:
        proc.kill()
        pytest.fail("hub harness failed: " + proc.stderr.read()[-500:])
    info = json.loads(line)
    yield info
    proc.terminate()
    proc.wait(timeout=10)


def jwks(hub):
    return httpx.get(hub["origin"] + "/.well-known/jwks.json").json()


def provider(hub, **kw):
    return HubTokenProvider(hub["origin"], "gm-agents", kw.pop("secret", hub["secret"]), env="dev", **kw)


def test_real_hub_tokens_per_audience_verified_by_reference_verifier(hub):
    keys = jwks(hub)

    async def go():
        p = provider(hub)  # un seul client httpx par boucle d'événements
        out = {}
        for aud, scope in (("rpg-rules", "rules:read"), ("rpg-codex", "codex:read"),
                           ("rpg-characters", "characters:state"), ("rpg-media", "media:generate")):
            out[aud] = (await p.token(aud, [scope]), scope)
        return out

    for aud, (tok, scope) in run(go()).items():
        claims = verify_token(tok, keys, issuer=hub["origin"], audience=aud)
        assert claims["sub"] == "service/gm-agents" and claims["token_use"] == "service"
        assert claims["roles"] == ["service"] and claims["scope"] == [scope]
        assert claims["campaigns"] == {"campaign/demo": "gm"}  # allocation de campagne MJ enregistrée côté hub
        assert claims["exp"] - claims["iat"] == 300 and not claims["iss"].startswith("urn:rpg:dev:")
    # un jeton d'une audience n'est pas valable pour une autre
    tok = run(go())["rpg-rules"][0]
    with pytest.raises(InvalidIdentity):
        verify_token(tok, keys, issuer=hub["origin"], audience="rpg-codex")


def test_real_hub_refuses_ungranted_scope_audience_and_bad_secret(hub):
    async def go():
        p = provider(hub)
        for aud, scope in (("rpg-rules", "rules:write"), ("rpg-hub", "hub:membership"), ("rpg-codex", "codex:write")):
            with pytest.raises(UpstreamUnavailable):
                await p.token(aud, [scope])
        with pytest.raises(UpstreamUnavailable):
            await provider(hub, secret="x" * 43).token("rpg-rules", ["rules:read"])
        with pytest.raises(UpstreamUnavailable) as e:  # le hub n'a pas d'identité « vue joueur » : refus, pas de repli MJ
            await p.token("rpg-codex", ["codex:read"], view="player")
        assert e.value.reason == "player_view_unavailable"

    run(go())


def test_hub_scope_vocabulary_is_accepted_for_users_only():
    from rpg_gm_agents.auth import Principal
    from rpg_gm_agents.errors import Forbidden

    def principal(use, *scope):
        return Principal({"sub": "user/x" if use == "user" else "service/x", "token_use": use, "scope": list(scope), "campaigns": {}})

    user = principal("user", "gm-agents:read", "gm-agents:write", "gm-agents:run")  # ce que le hub émet réellement
    for needed in ("gm-agents:turn", "gm-agents:consult", "gm-agents:generate", "gm-agents:run"):
        user.require_scope(needed)
    with pytest.raises(Forbidden):
        principal("user", "gm-agents:read").require_scope("gm-agents:turn")
    with pytest.raises(Forbidden):
        principal("user", "gm-agents:run").require_scope("gm-agents:generate")  # run n'ouvre pas la génération
    with pytest.raises(Forbidden):
        principal("service", "gm-agents:run").require_scope("gm-agents:turn")  # jamais pour un jeton machine
    principal("user", "gm-agents:turn").require_scope("gm-agents:turn")  # l'ancien scope reste accepté
