"""Lot 3 : une partie lancée à la volée par le hub ne doit pas attendre l'expiration des jetons machine en cache."""
import asyncio
import base64
import json

import httpx

from rpg_gm_agents.mcp_clients.tokens import HubTokenProvider


def jwt_like(campaigns):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip('=')
    return part({'alg': 'none'}) + '.' + part({'iss': 'http://127.0.0.1:1', 'campaigns': campaigns}) + '.sig'


def test_forget_without_drops_only_tokens_missing_the_campaign():
    grants = {'campaigns': {'campaign/old': 'gm'}}
    issued = []

    def hub(request):
        audience = json.loads(request.content)['audience']
        issued.append(audience)
        return httpx.Response(200, json={'access_token': jwt_like(dict(grants['campaigns'])), 'expires_in': 300})

    async def go():
        client = httpx.AsyncClient(transport=httpx.MockTransport(hub))
        p = HubTokenProvider('http://127.0.0.1:1', 'gm-agents', 's' * 40, client=client, env='dev')
        first = await p.token('rpg-table', ['table:read'])
        assert await p.token('rpg-table', ['table:read']) == first and issued == ['rpg-table']  # cache
        grants['campaigns']['campaign/new'] = 'gm'  # le hub accorde la nouvelle partie
        p.forget_without('campaign/old')
        assert await p.token('rpg-table', ['table:read']) == first  # rien à oublier : déjà autorisé
        p.forget_without('campaign/new')
        fresh = await p.token('rpg-table', ['table:read'])
        assert fresh != first and issued == ['rpg-table', 'rpg-table']
        p.forget_without('campaign/new')
        assert await p.token('rpg-table', ['table:read']) == fresh and len(issued) == 2
        await client.aclose()

    asyncio.run(go())
